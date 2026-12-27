"""Prices for the shop. All money is in whole paise."""


def checkout_total(items, code):
    """Total for a list of {"price", "quantity"} items with an optional discount code."""
    total = sum(item["price"] * item["quantity"] for item in items)
    code = code.upper()
    if code == "SAVE10":
        total -= sum(item["price"] for item in items) // 10
    elif code == "FLAT5000":
        total -= 5000
    return total
