import argparse
import os
import sys
import time
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    load_dotenv = __import__("dotenv", fromlist=["load_dotenv"]).load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

from dhanhq import DhanContext, dhanhq

CLIENT_ID = os.getenv("DHAN_CLIENT_ID")
ACCESS_TOKEN = os.getenv("DHAN_ACCESS_TOKEN")
dhan = dhanhq(DhanContext(CLIENT_ID, ACCESS_TOKEN))


def print_matching_order(order_id, label):
    resp = dhan.get_order_list()
    print(f"[{label} get_order_list status={resp.get('status')}]")
    if isinstance(resp.get("data"), list):
        for row in resp["data"]:
            oid = str(row.get("orderId") or row.get("order_id") or "")
            if oid == str(order_id):
                print(f"  RAW ORDER ROW: {row}")


def test_limit_and_cancel(sec_id, qty, limit_price=0.05):
    print(f"\n--- 1) LIMIT + CANCEL PROBE (SecID={sec_id}, Qty={qty}, Price={limit_price}) ---")
    place_resp = dhan.place_order(
        security_id=str(sec_id),
        exchange_segment=dhan.NSE_FNO,
        transaction_type=dhan.BUY,
        quantity=int(qty),
        order_type=dhan.LIMIT,
        product_type=dhan.INTRA,
        price=float(limit_price),
        tag="PROBE_LIMIT",
    )
    print(f"  PLACE RESP: {place_resp}")
    order_id = (place_resp.get("data") or {}).get("orderId") or place_resp.get("orderId")
    if not order_id:
        print("  No orderId returned; check token/market status/price.")
        return

    time.sleep(1.5)
    print_matching_order(order_id, "AFTER PLACE")

    cancel_resp = dhan.cancel_order(order_id=str(order_id))
    print(f"  CANCEL RESP: {cancel_resp}")
    time.sleep(1.5)
    print_matching_order(order_id, "AFTER CANCEL")


def test_cheap_market_roundtrip(sec_id, qty):
    print(f"\n--- 2) CHEAP MARKET BUY -> SELL ROUNDTRIP (SecID={sec_id}, Qty={qty}) ---")
    buy_resp = dhan.place_order(
        security_id=str(sec_id),
        exchange_segment=dhan.NSE_FNO,
        transaction_type=dhan.BUY,
        quantity=int(qty),
        order_type=dhan.MARKET,
        product_type=dhan.INTRA,
        price=0,
        tag="PROBE_MKT",
    )
    print(f"  BUY RESP: {buy_resp}")
    time.sleep(1.5)
    pos_after_buy = dhan.get_positions()
    print(f"  POSITIONS AFTER BUY: {pos_after_buy}")

    sell_resp = dhan.place_order(
        security_id=str(sec_id),
        exchange_segment=dhan.NSE_FNO,
        transaction_type=dhan.SELL,
        quantity=int(qty),
        order_type=dhan.MARKET,
        product_type=dhan.INTRA,
        price=0,
        tag="PROBE_MKT",
    )
    print(f"  SELL RESP: {sell_resp}")
    time.sleep(1.5)
    pos_after_sell = dhan.get_positions()
    print(f"  POSITIONS AFTER SELL: {pos_after_sell}")


def main():
    parser = argparse.ArgumentParser(description="Dhan raw order/position field probe")
    parser.add_argument("--sec-id", required=True, help="Option security ID")
    parser.add_argument("--qty", type=int, default=65, help="Quantity (e.g., 1 lot = 65)")
    parser.add_argument("--limit-price", type=float, default=0.05, help="Low limit price for non-fill test")
    parser.add_argument("--execute-market", action="store_true", help="Also execute live MARKET BUY then SELL")
    args = parser.parse_args()

    test_limit_and_cancel(args.sec_id, args.qty, args.limit_price)
    if args.execute_market:
        test_cheap_market_roundtrip(args.sec_id, args.qty)


if __name__ == "__main__":
    main()