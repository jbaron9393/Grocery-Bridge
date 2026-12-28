import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlencode

import requests
from flask import Flask, jsonify, redirect, render_template, request, session, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-change-me")

KROGER_CLIENT_ID = os.environ.get("KROGER_CLIENT_ID", "")
KROGER_CLIENT_SECRET = os.environ.get("KROGER_CLIENT_SECRET", "")
KROGER_REDIRECT_URI = os.environ.get(
    "KROGER_REDIRECT_URI",
    "https://grocery-bridge.onrender.com/callback",
)
KROGER_API = "https://api.kroger.com/v1"
KROGER_AUTHORIZE = f"{KROGER_API}/connect/oauth2/authorize"
KROGER_TOKEN = f"{KROGER_API}/connect/oauth2/token"
KROGER_SCOPES = "product.compact cart.basic:write profile.compact"

# Central Park King Soopers, 10406 E Martin Luther King Jr Blvd, Denver CO 80238
# Kroger store URL identifies it as division 620 / store 00123.
DEFAULT_LOCATION_ID = "62000123"
DEFAULT_STORE_NAME = "King Soopers – Central Park"
DEFAULT_STORE_ADDRESS = "10406 E Martin Luther King Jr Blvd, Denver, CO 80238"

# Simple server-side token store for this personal prototype.
# Render may clear it when the service restarts/spins down, in which case just reconnect.
TOKENS = {}

CATEGORIES = {
    "produce", "herbs & spices", "pasta & grain", "condiments & oils",
    "bakery & bread", "meat", "baking", "cheese", "dairy & eggs", "other"
}

PREP_WORD = (
    r"(?:(?:finely|roughly|thinly|coarsely|freshly)\s+)*"
    r"(?:diced|minced|juiced|sliced|halved|quartered|seeded|deseeded|cored|"
    r"trimmed|beaten|crumbled|chopped|peeled|divided|rinsed|drained|grated)\b"
)
# Without a comma, keep product descriptions such as "organic sliced bread".
PREP_SUFFIX = re.compile(
    rf"(?:,\s*{PREP_WORD}|\s+{PREP_WORD}(?=$|[,;.]|\s+(?:and|then|into|in|to|or)\b)"
    r"|(?:,\s*|\s+)(?:cut\s+(?:into|in|to)|to taste|for garnish)\b).*$",
    re.I,
)
MEASURE_NOTE = re.compile(
    r"\(\s*(?:(?:about|approx\.?|approximately)\s+)?[\d¼½¾⅓⅔⅛⅜⅝⅞][^()]*\)", re.I,
)

LEADING_AMOUNT = re.compile(
    r"^\s*(?:\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?|[¼½¾⅓⅔⅛⅜⅝⅞])\s*"
    r"(?:(?:cups?|tbsp|tablespoons?|tsp|teaspoons?|lbs?|pounds?|oz|ounces?|pints?|quarts?|gallons?|"
    r"cloves?|cans?|packages?|pkgs?|bags?|bunch(?:es)?|heads?|slices?|pieces?|grams?|kg|g|ml)\b\.?\s*(?:of\s+)?)?\s*",
    re.IGNORECASE,
)


def search_term_for(line):
    term = MEASURE_NOTE.sub(" ", line)
    term = PREP_SUFFIX.sub("", term.strip()).strip()
    term = re.sub(r"[,;]\s*\d+\s*$", "", term)
    term = re.sub(r",?\s*optional\b", "", term, flags=re.I).strip()
    term = LEADING_AMOUNT.sub("", term).strip()
    term = re.sub(r"^(?:large|medium|small)\s+", "", term, flags=re.I)
    term = re.sub(r"\b(?:uncooked|beaten|crumbled)\b\s*", "", term, flags=re.I)
    term = re.sub(r"\s+", " ", term).strip(" ,.-")

    replacements = {
        "garlic cloves": "garlic",
        "short-grain or jasmine rice": "jasmine rice",
        "tin foil": "aluminum foil",
    }
    lower = term.lower()
    if lower in replacements:
        term = replacements[lower]
    return term


def capitalize_item(text):
    """Capitalize the first character without changing useful internal capitalization."""
    if not text:
        return text
    return text[0].upper() + text[1:]


def parse_list(text):
    items = []
    category = "Other"
    for line_index, raw in enumerate(text.splitlines()):
        line = raw.strip().strip("*").strip()
        if not line:
            continue
        if line.lower() in CATEGORIES:
            category = line.title()
            continue

        optional = bool(re.search(r"\boptional\b", line, re.I))
        search_term = search_term_for(line)
        if not search_term:
            continue
        items.append({
            "line_index": line_index,
            "category": category,
            "original": line,
            "cleaned": capitalize_item(search_term),
            "optional": optional,
        })
    return items


def token_for_session():
    sid = session.get("sid")
    if not sid:
        return None
    token = TOKENS.get(sid)
    if not token:
        return None
    if token.get("expires_at", 0) <= time.time() + 30:
        return None
    return token


def kroger_headers():
    token = token_for_session()
    if not token:
        return None
    return {"Authorization": f"Bearer {token['access_token']}", "Accept": "application/json"}


def product_choices(term, access_token, limit=4):
    headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
    response = requests.get(
        f"{KROGER_API}/products",
        headers=headers,
        params={
            "filter.term": term,
            "filter.locationId": DEFAULT_LOCATION_ID,
            "filter.limit": limit,
        },
        timeout=8,
    )
    response.raise_for_status()
    choices = []
    for product in response.json().get("data", []):
        item = (product.get("items") or [{}])[0]
        price = item.get("price") or {}
        inventory = item.get("inventory") or {}
        image_url = None
        for image in product.get("images") or []:
            if image.get("perspective") == "front" or image.get("featured"):
                sizes = image.get("sizes") or []
                preferred = next((s for s in sizes if s.get("size") in ("medium", "small")), None)
                if preferred:
                    image_url = preferred.get("url")
                    break
        choices.append({
            "upc": product.get("upc") or product.get("productId"),
            "description": product.get("description", "Product"),
            "brand": product.get("brand", ""),
            "size": item.get("size", ""),
            "price": price.get("promo") or price.get("regular"),
            "stock": inventory.get("stockLevel", ""),
            "image": image_url,
        })
    return choices


@app.route("/", methods=["GET", "POST"])
def index():
    text = ""
    items = []
    if request.method == "POST":
        text = request.form.get("shopping_list", "")
        items = parse_list(text)
    return render_template(
        "index.html",
        text=text,
        items=items,
        connected=token_for_session() is not None,
        connected_profile=session.get("kroger_profile_id"),
        oauth_error=session.pop("oauth_error", None),
        cart_message=session.pop("cart_message", None),
        store_name=DEFAULT_STORE_NAME,
        store_address=DEFAULT_STORE_ADDRESS,
    )


@app.post("/match")
def match_products():
    token = token_for_session()
    if not token:
        session["oauth_error"] = "Please connect King Soopers before matching products."
        return redirect(url_for("index"))

    text = request.form.get("shopping_list", "")
    items = parse_list(text)
    if not items:
        session["cart_message"] = "I couldn't find any grocery items in that list."
        return redirect(url_for("index"))

    # Search ingredients in parallel. A long grocery list used to perform one API request
    # at a time, which could exceed Gunicorn/Render's request timeout and crash the page.
    access_token = token["access_token"]
    max_workers = min(12, max(1, len(items)))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_index = {
            executor.submit(product_choices, item["cleaned"], access_token): idx
            for idx, item in enumerate(items)
        }
        for future in as_completed(future_to_index):
            idx = future_to_index[future]
            try:
                items[idx]["choices"] = future.result()
            except requests.RequestException as exc:
                items[idx]["choices"] = []
                response = getattr(exc, "response", None)
                items[idx]["error"] = f"Kroger search failed ({response.status_code})" if response is not None else "Kroger search timed out"
            except Exception:
                items[idx]["choices"] = []
                items[idx]["error"] = "Product search failed for this item"

    return render_template(
        "match.html",
        items=items,
        text=text,
        store_name=DEFAULT_STORE_NAME,
        store_address=DEFAULT_STORE_ADDRESS,
    )


@app.get("/search-products")
def search_products():
    token = token_for_session()
    if not token:
        return jsonify({"error": "Your King Soopers connection expired. Please reconnect."}), 401

    term = request.args.get("q", "").strip()
    if not term:
        return jsonify({"error": "Enter something to search for."}), 400

    try:
        choices = product_choices(term, token["access_token"], limit=12)
        return jsonify({"term": term, "choices": choices})
    except requests.RequestException as exc:
        response = getattr(exc, "response", None)
        if response is not None:
            return jsonify({"error": f"King Soopers search failed ({response.status_code})."}), 502
        return jsonify({"error": "King Soopers search timed out. Try again."}), 504
    except Exception:
        return jsonify({"error": "Product search failed. Try again."}), 500


@app.post("/add-to-cart")
def add_to_cart():
    if not token_for_session():
        session["oauth_error"] = "Your King Soopers connection expired. Please reconnect."
        return redirect(url_for("index"))

    upcs = request.form.getlist("selected_upc")
    quantities = request.form.getlist("selected_quantity") or ["1"] * len(upcs)
    if len(quantities) != len(upcs):
        return "Missing product quantities.", 400

    totals = {}
    for upc, amount in zip(upcs, quantities):
        if not re.fullmatch(r"[1-9][0-9]?", amount):
            return "Choose a quantity from 1 to 99.", 400
        if upc:
            totals[upc] = totals.get(upc, 0) + int(amount)
    items = [
        {"upc": upc, "quantity": quantity, "modality": "PICKUP"}
        for upc, quantity in totals.items()
    ]

    if not items:
        session["cart_message"] = "No products were selected."
        return redirect(url_for("index"))

    try:
        response = requests.put(
            f"{KROGER_API}/cart/add",
            headers={**kroger_headers(), "Content-Type": "application/json"},
            json={"items": items},
            timeout=20,
        )
        response.raise_for_status()
        session["cart_message"] = f"✅ Added {len(items)} selected product{'s' if len(items) != 1 else ''} to your King Soopers cart."
    except requests.RequestException as exc:
        detail = ""
        if getattr(exc, "response", None) is not None:
            detail = f" ({exc.response.status_code}: {exc.response.text[:300]})"
        session["cart_message"] = f"Could not add products to cart{detail}"

    return redirect(url_for("index"))


@app.get("/connect")
def connect():
    if not KROGER_CLIENT_ID or not KROGER_CLIENT_SECRET:
        session["oauth_error"] = "Kroger credentials are missing in Render environment variables."
        return redirect(url_for("index"))

    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    params = {
        "scope": KROGER_SCOPES,
        "response_type": "code",
        "client_id": KROGER_CLIENT_ID,
        "redirect_uri": KROGER_REDIRECT_URI,
        "state": state,
    }
    return redirect(f"{KROGER_AUTHORIZE}?{urlencode(params)}")


@app.get("/callback")
def callback():
    error = request.args.get("error")
    if error:
        session["oauth_error"] = request.args.get("error_description", error)
        return redirect(url_for("index"))

    state = request.args.get("state")
    expected_state = session.pop("oauth_state", None)
    if not state or not expected_state or not secrets.compare_digest(state, expected_state):
        session["oauth_error"] = "Kroger sign-in failed: invalid OAuth state."
        return redirect(url_for("index"))

    code = request.args.get("code")
    if not code:
        session["oauth_error"] = "Kroger did not return an authorization code."
        return redirect(url_for("index"))

    try:
        response = requests.post(
            KROGER_TOKEN,
            auth=(KROGER_CLIENT_ID, KROGER_CLIENT_SECRET),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": KROGER_REDIRECT_URI,
            },
            timeout=20,
        )
        response.raise_for_status()
        token = response.json()
        token["expires_at"] = time.time() + int(token.get("expires_in", 1800))

        sid = session.get("sid") or secrets.token_urlsafe(24)
        session["sid"] = sid
        TOKENS[sid] = token

        profile = requests.get(
            f"{KROGER_API}/identity/profile",
            headers={"Authorization": f"Bearer {token['access_token']}"},
            timeout=20,
        )
        if profile.ok:
            session["kroger_profile_id"] = profile.json().get("data", {}).get("id")
    except requests.RequestException as exc:
        detail = ""
        if getattr(exc, "response", None) is not None:
            detail = f" ({exc.response.status_code}: {exc.response.text[:300]})"
        session["oauth_error"] = f"Could not connect to Kroger{detail}"

    return redirect(url_for("index"))


@app.get("/disconnect")
def disconnect():
    sid = session.pop("sid", None)
    if sid:
        TOKENS.pop(sid, None)
    session.pop("kroger_profile_id", None)
    return redirect(url_for("index"))


@app.get("/health")
def health():
    return {"status": "ok"}


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
