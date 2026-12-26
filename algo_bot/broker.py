"""Everything the bot asks FYERS for: prices, option contracts and live orders."""

import csv
import math
import time
from datetime import date, datetime

import requests

from fyers_market import IST, Market, SessionExpired

INDEX = "NSE:NIFTY50-INDEX"
FNO_URL = "https://public.fyers.in/sym_details/NSE_FO.csv"

# FYERS order book status codes.
CANCELLED, FILLED, TRANSIT, REJECTED, PENDING = 1, 2, 4, 5, 6
WORKING = (TRANSIT, PENDING)
BUY, SELL = 1, -1
MARKET_ORDER, STOP_LIMIT_ORDER = 2, 4
TICK = 0.05


def read_options(text: str) -> list[dict]:
    """Nifty option contracts from the FYERS F&O symbol file."""
    found = []
    for row in csv.reader(text.splitlines()):
        if len(row) < 17 or row[13] != "NIFTY" or row[16] not in ("CE", "PE"):
            continue
        found.append({
            "symbol": row[9],
            "lot": int(row[3]),
            "expiry": datetime.fromtimestamp(int(row[8]), IST).date(),
            "strike": int(float(row[15])),
            "type": row[16],
        })
    return found


class Broker:
    def __init__(self, market: Market) -> None:
        self.market = market
        self.options: list[dict] = []
        self.options_day: date | None = None

    def candles(self, day: date, symbol: str = INDEX) -> list:
        response = self.market._call("history", {
            "symbol": symbol, "resolution": "1", "date_format": "1",
            "range_from": str(day), "range_to": str(day), "cont_flag": "1",
        })
        return sorted(response.get("candles", []))

    def history(self, first: date, last: date) -> list:
        """5-minute index candles, for the averages to start from."""
        response = self.market._call("history", {
            "symbol": INDEX, "resolution": "5", "date_format": "1",
            "range_from": str(first), "range_to": str(last), "cont_flag": "1",
        })
        return sorted(response.get("candles", []))

    def prices(self, symbols: list[str]) -> dict[str, float]:
        return {name: quote["price"] for name, quote in self.market.quotes(symbols).items()}

    def load_options(self, day: date) -> None:
        if self.options_day != day:
            reply = requests.get(FNO_URL, timeout=60)
            reply.raise_for_status()
            options = read_options(reply.text)
            if not options:
                raise ValueError("No Nifty options found in the FYERS symbol file.")
            self.options, self.options_day = options, day

    def option(self, day: date, strike: int, kind: str, expiry: str) -> dict:
        self.load_options(day)
        dates = sorted({o["expiry"] for o in self.options if o["expiry"] >= day})
        position = 0 if expiry == "current" else 1
        if len(dates) <= position:
            raise ValueError("That expiry is not listed.")
        for option in self.options:
            if (option["expiry"], option["strike"], option["type"]) == (
                    dates[position], strike, kind):
                return option
        raise ValueError(f"No {strike} {kind} contract for {dates[position]}.")

    # ---- live orders -------------------------------------------------------

    def orders(self, symbol: str, side: int) -> list[dict]:
        book = self.market._call("orderbook", None).get("orderBook", [])
        return [o for o in book if o.get("symbol") == symbol and o.get("side") == side
                and o.get("productType") == "INTRADAY"]

    def net_quantity(self, symbol: str) -> int:
        positions = self.market._call("positions", None).get("netPositions", [])
        return sum(p.get("netQty", 0) for p in positions
                   if p.get("symbol") == symbol and p.get("productType") == "INTRADAY")

    def place(self, symbol: str, quantity: int, side: int) -> str:
        response = self.market._call("place_order", {
            "symbol": symbol, "qty": quantity, "type": MARKET_ORDER, "side": side,
            "productType": "INTRADAY", "limitPrice": 0, "stopPrice": 0,
            "validity": "DAY", "disclosedQty": 0, "offlineOrder": False,
        })
        return str(response.get("id", ""))

    def place_stop(self, symbol: str, quantity: int, trigger: float) -> str:
        """A sell that rests at the exchange until the option falls to `trigger`.

        NSE takes only stop-limit orders for options. The limit is set well
        below the trigger so that it fills in a fast market.
        """
        limit = max(TICK, trigger - max(5.0, trigger * 0.1))
        response = self.market._call("place_order", {
            "symbol": symbol, "qty": quantity, "type": STOP_LIMIT_ORDER, "side": SELL,
            "productType": "INTRADAY", "limitPrice": round(round(limit / TICK) * TICK, 2),
            "stopPrice": trigger, "validity": "DAY", "disclosedQty": 0,
            "offlineOrder": False,
        })
        return str(response.get("id", ""))

    def cancel(self, order_id: str) -> None:
        self.market._call("cancel_order", {"id": order_id})


def live_entry(broker: Broker, trade: dict) -> None:
    """Find out what happened to the buy order and update the trade."""
    # Orders of earlier trades today are never mistaken for this one.
    matches = [o for o in broker.orders(trade["symbol"], BUY)
               if str(o.get("id")) not in trade.get("earlier_orders", [])]
    if trade.get("order_id"):
        matches = [o for o in matches if str(o.get("id")) == trade["order_id"]]
    if not matches:
        # Never appeared: give FYERS a little time before calling it failed.
        if time.time() - trade["sent"] > 15 and not trade.get("order_id"):
            if broker.net_quantity(trade["symbol"]) <= 0:
                trade.update(state="closed", reason="order failed")
            else:
                trade["state"] = "open"
        return
    order = matches[-1]
    trade["order_id"] = str(order.get("id"))
    if order.get("status") == FILLED:
        trade.update(state="open", option_entry=order.get("tradedPrice"))
    elif order.get("status") in (REJECTED, CANCELLED):
        held = broker.net_quantity(trade["symbol"])
        if held > 0:  # partly filled
            trade.update(state="open", option_entry=order.get("tradedPrice"),
                         quantity=min(held, trade["quantity"]))
        else:
            trade.update(state="closed", reason="order rejected",
                         note=order.get("message", ""))


def stop_trigger(entry: float, max_loss: float, quantity: int) -> float | None:
    """Option price at which the loss reaches `max_loss`, or None if it can't."""
    price = entry - max_loss / quantity
    if price < TICK:
        return None
    return round(math.ceil(price / TICK - 1e-6) * TICK, 2)


def find_stop(sells: list[dict], trade: dict) -> dict | None:
    """The bot's stop-loss order, even if FYERS never confirmed its id."""
    if "stop_sent" not in trade:
        return None
    for order in sells:
        if str(order.get("id")) in trade.get("earlier_orders", []):
            continue
        if trade.get("stop_id"):
            if str(order.get("id")) == trade["stop_id"]:
                return order
        elif (order.get("type") == STOP_LIMIT_ORDER and order.get("qty") == trade["quantity"]
              and abs(order.get("stopPrice", 0) - trade["stop_trigger"]) < 0.01):
            return order
    return None


def check_stop(broker: Broker, trade: dict) -> str | None:
    """Watch an open live trade. Returns why it must now be closed, if it must."""
    stop = find_stop(broker.orders(trade["symbol"], SELL), trade)
    if stop:
        trade["stop_id"] = str(stop.get("id"))
        if stop.get("status") == FILLED:
            return "exchange stop-loss"
    # Sold by hand: the resting stop must go, or it could open a short position.
    if time.time() - trade["sent"] > 30 and broker.net_quantity(trade["symbol"]) <= 0:
        return "closed outside the bot"
    if stop and stop.get("status") in WORKING:
        trade["warning"] = ""
    elif stop or time.time() - trade.get("stop_sent", 0) > 15:
        detail = (stop or {}).get("message", "")
        trade["warning"] = ("NO STOP-LOSS IS RESTING AT FYERS for this trade. "
                            f"The bot is still watching it; check your order book. {detail}")
    return None


def live_exit(broker: Broker, trade: dict) -> None:
    """Sell what is held, never more, and never while another sell is working.

    Selling twice would leave a short option position. FYERS can be slow to
    update positions, so filled sell orders are counted as well.
    """
    for order in broker.orders(trade["symbol"], BUY):
        if str(order.get("id")) == trade.get("order_id") and order.get("status") in WORKING:
            broker.cancel(trade["order_id"])
            return
    sells = broker.orders(trade["symbol"], SELL)
    # The resting stop-loss is cancelled first, so it can never sell a second time.
    stop = find_stop(sells, trade)
    if stop and stop.get("status") in WORKING:
        broker.cancel(str(stop.get("id")))
        return
    if not stop and "stop_sent" in trade:
        if not trade.get("stop_id"):
            if time.time() - trade["stop_sent"] < 15:
                return  # it may not be listed yet
        elif not trade.get("stop_cancelled"):
            broker.cancel(trade["stop_id"])
            trade["stop_cancelled"] = True
            return
    if any(o.get("status") in WORKING for o in sells):
        return
    filled = sum(o.get("filledQty", 0) for o in sells)
    # Sells that were there before the first attempt belong to something else.
    by_stop = stop.get("filledQty", 0) if stop else 0
    sold = filled - trade.setdefault("sold_before", filled - by_stop)
    remaining = trade["quantity"] - sold
    held = broker.net_quantity(trade["symbol"])
    if remaining <= 0 or held <= 0:
        if sold <= 0 and time.time() - trade["sent"] < 10:
            return  # a fresh buy may not show in positions yet
        price = next((o.get("tradedPrice") for o in reversed(sells)
                      if o.get("status") == FILLED), None) if sold > 0 else None
        trade.update(state="closed", option_exit=price)
        if price is None:
            trade["note"] = "Closed outside the bot; check the fill price in FYERS."
        return
    if time.time() - trade.get("exit_sent", 0) < 5:
        return  # the last attempt may not be listed yet
    trade["exit_sent"] = time.time()
    broker.place(trade["symbol"], min(remaining, held), SELL)


__all__ = ["Broker", "INDEX", "SessionExpired", "check_stop", "live_entry", "live_exit",
           "read_options", "stop_trigger"]
