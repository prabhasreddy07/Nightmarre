"""
CloudBite — Next-Gen Online Food Delivery Platform
Single-file Flask backend integrated with AWS DynamoDB, SNS, IAM, and EC2.

Strict Security Policy:
- Uses Boto3's default credential provider chain (IAM instance profile on EC2).
- Never uses static access keys, secret keys, or hardcoded credentials.
- Automatically falls back to LOCAL DEMO MODE with persistent JSON storage
  when AWS authentication or DynamoDB tables are unavailable locally.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, PartialCredentialsError
from flask import Flask, abort, jsonify, render_template, request

# ---------------------------------------------------------------------------
# Logging & Base Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cloudbite")

BASE_DIR = Path(__file__).resolve().parent
DEMO_DATA_FILE = BASE_DIR / "local_demo_data.json"

AWS_REGION = os.getenv("AWS_REGION", "ap-south-1").strip() or "ap-south-1"
FOOD_RESTAURANTS_TABLE = os.getenv("FOOD_RESTAURANTS_TABLE", "ProjectRestaurants").strip() or "ProjectRestaurants"
FOOD_MENU_TABLE = os.getenv("FOOD_MENU_TABLE", "ProjectMenu").strip() or "ProjectMenu"
FOOD_ORDERS_TABLE = os.getenv("FOOD_ORDERS_TABLE", "ProjectOrders").strip() or "ProjectOrders"
SNS_TOPIC_ARN = os.getenv("SNS_TOPIC_ARN", "").strip()
FORCE_LOCAL_DEMO = os.getenv("FORCE_LOCAL_DEMO", "false").strip().lower() in {"1", "true", "yes"}

app = Flask(
    __name__,
    template_folder=str(BASE_DIR / "templates"),
    static_folder=str(BASE_DIR / "static"),
)
app.config["JSON_SORT_KEYS"] = False
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # 2 MB safety limit

# ---------------------------------------------------------------------------
# Constants & Domain Rules
# ---------------------------------------------------------------------------
ORDER_STATUSES = [
    "PLACED",
    "CONFIRMED",
    "PREPARING",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
    "CANCELLED",
]

VALID_TRANSITIONS: Dict[str, List[str]] = {
    "PLACED": ["CONFIRMED", "CANCELLED"],
    "CONFIRMED": ["PREPARING", "CANCELLED"],
    "PREPARING": ["OUT_FOR_DELIVERY"],
    "OUT_FOR_DELIVERY": ["DELIVERED"],
    "DELIVERED": [],
    "CANCELLED": [],
}

CANCELLABLE_STATUSES = {"PLACED", "CONFIRMED"}

PAYMENT_METHODS = {"UPI", "CARD", "COD", "WALLET"}

SPICE_LEVELS = {"Mild", "Medium", "Hot", "Fiery", "None"}

TAX_RATE = Decimal("0.05")  # 5% GST

PROMO_CODES: Dict[str, Dict[str, Any]] = {
    "CLOUDBITE20": {
        "code": "CLOUDBITE20",
        "type": "percent",
        "value": Decimal("20"),
        "max_discount": Decimal("250"),
        "min_order": Decimal("299"),
        "description": "20% off up to ₹250 on orders ₹299+",
    },
    "WELCOME100": {
        "code": "WELCOME100",
        "type": "flat",
        "value": Decimal("100"),
        "max_discount": Decimal("100"),
        "min_order": Decimal("350"),
        "description": "Flat ₹100 off on orders ₹350+",
    },
    "FREESHIP": {
        "code": "FREESHIP",
        "type": "free_delivery",
        "value": Decimal("0"),
        "max_discount": Decimal("99"),
        "min_order": Decimal("199"),
        "description": "Free delivery on orders ₹199+",
    },
    "AWSLAUNCH": {
        "code": "AWSLAUNCH",
        "type": "percent",
        "value": Decimal("15"),
        "max_discount": Decimal("200"),
        "min_order": Decimal("249"),
        "description": "15% off up to ₹200 celebrating cloud launch",
    },
}

DEFAULT_IMAGES = {
    "indian": "/static/images/rest-spice.jpg",
    "pizza": "/static/images/rest-pizza.jpg",
    "italian": "/static/images/rest-pizza.jpg",
    "sushi": "/static/images/rest-sushi.jpg",
    "japanese": "/static/images/rest-sushi.jpg",
    "burger": "/static/images/rest-burger.jpg",
    "american": "/static/images/rest-burger.jpg",
    "healthy": "/static/images/hero-feast.jpg",
    "bowls": "/static/images/hero-feast.jpg",
    "mediterranean": "/static/images/hero-feast.jpg",
    "dessert": "/static/images/rest-dessert.jpg",
    "bakery": "/static/images/rest-dessert.jpg",
}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^[+]?[0-9\s\-()]{8,18}$")

# ---------------------------------------------------------------------------
# Serialization & Validation Helpers
# ---------------------------------------------------------------------------
def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def to_decimal(value: Any, default: Optional[Decimal] = None) -> Decimal:
    if isinstance(value, Decimal):
        return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if value is None or value == "":
        if default is not None:
            return default
        raise ValueError("Numeric value is required.")
    try:
        d = Decimal(str(value))
        if not d.is_finite():
            raise ValueError("Numeric value must be finite.")
        return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid numeric value: {value}") from exc


def to_float_json(obj: Any) -> Any:
    """Recursively convert DynamoDB Decimal values into JSON-serializable floats/ints."""
    if isinstance(obj, Decimal):
        if obj % 1 == 0:
            return int(obj)
        return float(obj)
    if isinstance(obj, list):
        return [to_float_json(item) for item in obj]
    if isinstance(obj, dict):
        return {k: to_float_json(v) for k, v in obj.items()}
    return obj


def to_dynamo_value(obj: Any) -> Any:
    """Recursively convert floats to Decimal for Boto3 DynamoDB writes."""
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        return Decimal(str(obj)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if isinstance(obj, int):
        return obj
    if isinstance(obj, list):
        return [to_dynamo_value(item) for item in obj]
    if isinstance(obj, dict):
        return {k: to_dynamo_value(v) for k, v in obj.items()}
    return obj


def slugify_id(prefix: str, text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:24] or "item"
    return f"{prefix}-{slug}-{uuid.uuid4().hex[:6]}"


def pick_default_image(cuisine: str) -> str:
    c = (cuisine or "").lower()
    for key, path in DEFAULT_IMAGES.items():
        if key in c:
            return path
    return "/static/images/hero-feast.jpg"


def safe_str(value: Any, max_len: int = 500) -> str:
    if value is None:
        return ""
    return str(value).strip()[:max_len]


def is_valid_image_url(url: str) -> bool:
    if not url:
        return True
    return url.startswith("/") or url.startswith("https://") or url.startswith("http://")


def parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def calculate_promo_discount(promo_code: str, subtotal: Decimal, delivery_fee: Decimal) -> Tuple[Decimal, Optional[Dict[str, Any]], Optional[str]]:
    code = (promo_code or "").strip().upper()
    if not code:
        return Decimal("0.00"), None, None
    promo = PROMO_CODES.get(code)
    if not promo:
        return Decimal("0.00"), None, f"Promo code '{code}' is invalid or expired."
    if subtotal < promo["min_order"]:
        return Decimal("0.00"), None, f"Add ₹{promo['min_order'] - subtotal:.2f} more to use {code}."

    if promo["type"] == "percent":
        discount = (subtotal * promo["value"] / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        discount = min(discount, promo["max_discount"])
    elif promo["type"] == "flat":
        discount = min(promo["value"], subtotal)
    elif promo["type"] == "free_delivery":
        discount = delivery_fee
    else:
        discount = Decimal("0.00")

    return discount, {
        "code": promo["code"],
        "description": promo["description"],
        "discount": float(discount),
    }, None


# ---------------------------------------------------------------------------
# Realistic Seed Data
# ---------------------------------------------------------------------------
def build_seed_data() -> Dict[str, Any]:
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def ts(minutes_ago: int) -> str:
        return (now - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")

    restaurants = [
        {
            "restaurant_id": "rest-royal-spice",
            "name": "Royal Spice House",
            "cuisine": "Indian",
            "tagline": "Slow-cooked Hyderabadi biryanis & charcoal tandoor",
            "description": "Family-recipe Mughlai and Hyderabadi delicacies sealed in copper handis with aged basmati, Kashmiri saffron, and house-ground masalas.",
            "rating": 4.8,
            "review_count": 1428,
            "delivery_time_mins": 28,
            "delivery_fee": 35,
            "min_order": 199,
            "price_tier": "₹₹",
            "image_url": "/static/images/rest-spice.jpg",
            "address": "14 Jubilee Hills Road, Hyderabad",
            "is_open": True,
            "featured": True,
            "tags": ["Biryani", "North Indian", "Tandoor", "Family Combos"],
            "created_at": ts(4320),
            "updated_at": ts(120),
        },
        {
            "restaurant_id": "rest-napoli-fire",
            "name": "Napoli Wood-Fired",
            "cuisine": "Pizza",
            "tagline": "48-hour sourdough crusts blistered at 485°C",
            "description": "Authentic Neapolitan pizzeria crafting blistered sourdough pies with imported San Marzano DOP tomatoes, fior di latte, and fresh basil.",
            "rating": 4.7,
            "review_count": 982,
            "delivery_time_mins": 24,
            "delivery_fee": 29,
            "min_order": 249,
            "price_tier": "₹₹",
            "image_url": "/static/images/rest-pizza.jpg",
            "address": "88 Indiranagar 100ft Rd, Bengaluru",
            "is_open": True,
            "featured": True,
            "tags": ["Neapolitan", "Sourdough", "Wood-Fired", "Italian"],
            "created_at": ts(4200),
            "updated_at": ts(90),
        },
        {
            "restaurant_id": "rest-kyoto-zen",
            "name": "Kyoto Zen Sushi",
            "cuisine": "Sushi",
            "tagline": "Chef-cut nigiri, dragon rolls & warm ramen",
            "description": "Minimalist Japanese kitchen delivering chilled sashimi-grade fish, crispy tempura rolls, and umami-rich slow-simmered broths.",
            "rating": 4.9,
            "review_count": 764,
            "delivery_time_mins": 32,
            "delivery_fee": 49,
            "min_order": 299,
            "price_tier": "₹₹₹",
            "image_url": "/static/images/rest-sushi.jpg",
            "address": "22 Bandra West, Pali Hill, Mumbai",
            "is_open": True,
            "featured": True,
            "tags": ["Sushi", "Sashimi", "Japanese", "Ramen"],
            "created_at": ts(3900),
            "updated_at": ts(60),
        },
        {
            "restaurant_id": "rest-smashcraft",
            "name": "SmashCraft Burgers",
            "cuisine": "Burgers",
            "tagline": "Lacy-edge smash patties & truffle-dusted fries",
            "description": "Double-seared smash burgers on butter-toasted brioche buns paired with house pickles, aged cheddar, and twice-fried loaded sides.",
            "rating": 4.6,
            "review_count": 1150,
            "delivery_time_mins": 21,
            "delivery_fee": 25,
            "min_order": 149,
            "price_tier": "₹₹",
            "image_url": "/static/images/rest-burger.jpg",
            "address": "56 Koramangala 4th Block, Bengaluru",
            "is_open": True,
            "featured": True,
            "tags": ["Smash Burgers", "Fries", "Shakes", "Late Night"],
            "created_at": ts(3800),
            "updated_at": ts(45),
        },
        {
            "restaurant_id": "rest-verde-bowls",
            "name": "Verde Fresh Bowls",
            "cuisine": "Healthy",
            "tagline": "Macro-balanced poke, grain & Mediterranean bowls",
            "description": "Bright, nutrient-dense bowls built with farm-fresh greens, warm ancient grains, roasted proteins, and vibrant house dressings.",
            "rating": 4.8,
            "review_count": 612,
            "delivery_time_mins": 22,
            "delivery_fee": 20,
            "min_order": 199,
            "price_tier": "₹₹",
            "image_url": "/static/images/hero-feast.jpg",
            "address": "9 DLF CyberHub Promenade, Gurugram",
            "is_open": True,
            "featured": False,
            "tags": ["High Protein", "Poke", "Salads", "Gluten-Free"],
            "created_at": ts(3600),
            "updated_at": ts(30),
        },
        {
            "restaurant_id": "rest-sugar-ember",
            "name": "Sugar & Ember Patisserie",
            "cuisine": "Desserts",
            "tagline": "Warm molten cakes, tiramisu & artisan macarons",
            "description": "Small-batch French-inspired patisserie baking decadent celebration desserts, single-origin chocolate tarts, and silky espresso tiramisu.",
            "rating": 4.9,
            "review_count": 889,
            "delivery_time_mins": 19,
            "delivery_fee": 25,
            "min_order": 149,
            "price_tier": "₹₹",
            "image_url": "/static/images/rest-dessert.jpg",
            "address": "31 Khan Market Lane, New Delhi",
            "is_open": True,
            "featured": False,
            "tags": ["Bakery", "Cakes", "Chocolate", "Coffee"],
            "created_at": ts(3400),
            "updated_at": ts(15),
        },
    ]

    menu_items = [
        # Royal Spice House
        {"restaurant_id": "rest-royal-spice", "item_id": "item-rs-01", "name": "Hyderabadi Dum Chicken Biryani", "category": "Biryanis", "description": "Fragrant saffron basmati layered with marinated chicken, caramelized onions, and fresh mint. Served with mirchi ka salan & raita.", "price": 349, "is_veg": False, "is_bestseller": True, "is_available": True, "calories": 680, "prep_time_mins": 20, "spice_level": "Medium", "image_url": "/static/images/rest-spice.jpg", "rating": 4.9},
        {"restaurant_id": "rest-royal-spice", "item_id": "item-rs-02", "name": "Subz Zafrani Handi Biryani", "category": "Biryanis", "description": "Seasonal charred vegetables, paneer cubes, and rose water rice sealed beneath a flaky golden pastry crust.", "price": 299, "is_veg": True, "is_bestseller": True, "is_available": True, "calories": 560, "prep_time_mins": 18, "spice_level": "Medium", "image_url": "/static/images/rest-spice.jpg", "rating": 4.7},
        {"restaurant_id": "rest-royal-spice", "item_id": "item-rs-03", "name": "Smoked Butter Chicken", "category": "Curries", "description": "Tandoor-roasted chicken simmered in velvety tomato-cashew gravy finished with kasuri methi and cultured butter.", "price": 379, "is_veg": False, "is_bestseller": True, "is_available": True, "calories": 620, "prep_time_mins": 16, "spice_level": "Mild", "image_url": "/static/images/rest-spice.jpg", "rating": 4.8},
        {"restaurant_id": "rest-royal-spice", "item_id": "item-rs-04", "name": "Paneer Lababdar", "category": "Curries", "description": "Char-grilled cottage cheese cubes folded into a rich onion-tomato masala with toasted coriander and cream.", "price": 319, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 510, "prep_time_mins": 15, "spice_level": "Medium", "image_url": "/static/images/rest-spice.jpg", "rating": 4.7},
        {"restaurant_id": "rest-royal-spice", "item_id": "item-rs-05", "name": "Garlic Truffle Butter Naan (2 pcs)", "category": "Breads", "description": "Leavened clay-oven flatbread brushed with roasted garlic butter and sea salt flakes.", "price": 129, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 340, "prep_time_mins": 8, "spice_level": "None", "image_url": "/static/images/rest-spice.jpg", "rating": 4.6},
        {"restaurant_id": "rest-royal-spice", "item_id": "item-rs-06", "name": "Saffron Mango Lassi", "category": "Beverages", "description": "Thick Alphonso mango yogurt drink topped with crushed pistachios and Kashmiri saffron strands.", "price": 149, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 240, "prep_time_mins": 5, "spice_level": "None", "image_url": "/static/images/rest-spice.jpg", "rating": 4.8},

        # Napoli Wood-Fired
        {"restaurant_id": "rest-napoli-fire", "item_id": "item-nf-01", "name": "Classic Margherita DOP", "category": "Wood-Fired Pizzas", "description": "San Marzano tomato base, fresh buffalo mozzarella, Sicilian olive oil, and fragrant sweet basil on 48h sourdough.", "price": 399, "is_veg": True, "is_bestseller": True, "is_available": True, "calories": 720, "prep_time_mins": 14, "spice_level": "None", "image_url": "/static/images/rest-pizza.jpg", "rating": 4.9},
        {"restaurant_id": "rest-napoli-fire", "item_id": "item-nf-02", "name": "Diavola Hot Honey Pepperoni", "category": "Wood-Fired Pizzas", "description": "Crisped artisanal pepperoni cups, provolone, chili flakes, and a warm drizzle of wildflower hot honey.", "price": 529, "is_veg": False, "is_bestseller": True, "is_available": True, "calories": 890, "prep_time_mins": 15, "spice_level": "Hot", "image_url": "/static/images/rest-pizza.jpg", "rating": 4.8},
        {"restaurant_id": "rest-napoli-fire", "item_id": "item-nf-03", "name": "Truffle Funghi & Burrata", "category": "Wood-Fired Pizzas", "description": "Roasted cremini and shiitake mushrooms, thyme crema, black truffle oil, crowned with fresh creamy burrata.", "price": 549, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 780, "prep_time_mins": 16, "spice_level": "None", "image_url": "/static/images/rest-pizza.jpg", "rating": 4.8},
        {"restaurant_id": "rest-napoli-fire", "item_id": "item-nf-04", "name": "Charred Garlic Herb Knots", "category": "Sides", "description": "Six blistered dough knots tossed in roasted garlic confit, parmesan, and parsley. Served with marinara dip.", "price": 199, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 420, "prep_time_mins": 10, "spice_level": "None", "image_url": "/static/images/rest-pizza.jpg", "rating": 4.6},
        {"restaurant_id": "rest-napoli-fire", "item_id": "item-nf-05", "name": "Pesto Chicken Focaccia", "category": "Sides", "description": "Herb-roasted chicken, genovese basil pesto, sun-dried tomatoes, and mozzarella pressed in warm rosemary focaccia.", "price": 329, "is_veg": False, "is_bestseller": False, "is_available": True, "calories": 580, "prep_time_mins": 12, "spice_level": "Mild", "image_url": "/static/images/rest-pizza.jpg", "rating": 4.7},

        # Kyoto Zen Sushi
        {"restaurant_id": "rest-kyoto-zen", "item_id": "item-kz-01", "name": "Signature Salmon Dragon Roll", "category": "Sushi Rolls", "description": "8-piece inside-out roll with crispy prawn tempura, cucumber, avocado crown, seared salmon, and spicy yuzu mayo.", "price": 599, "is_veg": False, "is_bestseller": True, "is_available": True, "calories": 490, "prep_time_mins": 18, "spice_level": "Mild", "image_url": "/static/images/rest-sushi.jpg", "rating": 4.9},
        {"restaurant_id": "rest-kyoto-zen", "item_id": "item-kz-02", "name": "Chef's Nigiri Tasting (6 pcs)", "category": "Nigiri & Sashimi", "description": "Hand-pressed selection of Atlantic salmon, yellowfin tuna, and sea bass with freshly grated wasabi and pickled ginger.", "price": 689, "is_veg": False, "is_bestseller": True, "is_available": True, "calories": 380, "prep_time_mins": 16, "spice_level": "None", "image_url": "/static/images/rest-sushi.jpg", "rating": 4.9},
        {"restaurant_id": "rest-kyoto-zen", "item_id": "item-kz-03", "name": "Avocado Truffle Maki (8 pcs)", "category": "Sushi Rolls", "description": "Ripe Hass avocado, tempura asparagus, crispy shallots, and delicate white truffle ponzu glaze.", "price": 399, "is_veg": True, "is_bestseller": True, "is_available": True, "calories": 340, "prep_time_mins": 14, "spice_level": "None", "image_url": "/static/images/rest-sushi.jpg", "rating": 4.7},
        {"restaurant_id": "rest-kyoto-zen", "item_id": "item-kz-04", "name": "Spicy Miso Ramen Bowl", "category": "Ramen", "description": "18-hour savory broth, springy alkaline noodles, soft-boiled ajitama egg, charred corn, nori, and chili oil.", "price": 469, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 610, "prep_time_mins": 15, "spice_level": "Hot", "image_url": "/static/images/rest-sushi.jpg", "rating": 4.8},
        {"restaurant_id": "rest-kyoto-zen", "item_id": "item-kz-05", "name": "Steamed Sea Salt Edamame", "category": "Starters", "description": "Tender young soybeans lightly tossed with flaky Maldon sea salt and toasted sesame.", "price": 219, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 190, "prep_time_mins": 6, "spice_level": "None", "image_url": "/static/images/rest-sushi.jpg", "rating": 4.6},

        # SmashCraft Burgers
        {"restaurant_id": "rest-smashcraft", "item_id": "item-sc-01", "name": "Double Cheddar Smash Burger", "category": "Burgers", "description": "Two lacy-edge seared patties, double aged cheddar, caramelized onions, dill pickles, and signature smoky sauce on brioche.", "price": 349, "is_veg": False, "is_bestseller": True, "is_available": True, "calories": 760, "prep_time_mins": 12, "spice_level": "Mild", "image_url": "/static/images/rest-burger.jpg", "rating": 4.8},
        {"restaurant_id": "rest-smashcraft", "item_id": "item-sc-02", "name": "Crispy Truffle Mushroom Melt", "category": "Burgers", "description": "Golden herb-crusted portobello patty, melted Gruyère, garlic aioli, and peppery arugula inside a toasted potato bun.", "price": 309, "is_veg": True, "is_bestseller": True, "is_available": True, "calories": 640, "prep_time_mins": 12, "spice_level": "None", "image_url": "/static/images/rest-burger.jpg", "rating": 4.7},
        {"restaurant_id": "rest-smashcraft", "item_id": "item-sc-03", "name": "Nashville Fiery Chicken Burger", "category": "Burgers", "description": "Buttermilk-brined crunchy chicken glazed in cayenne chili oil with cooling buttermilk slaw and house pickles.", "price": 329, "is_veg": False, "is_bestseller": False, "is_available": True, "calories": 710, "prep_time_mins": 13, "spice_level": "Fiery", "image_url": "/static/images/rest-burger.jpg", "rating": 4.7},
        {"restaurant_id": "rest-smashcraft", "item_id": "item-sc-04", "name": "Truffle Parmesan Fries", "category": "Sides", "description": "Twice-fried skin-on golden shoestring fries dusted with aged parmesan, parsley, and white truffle oil.", "price": 179, "is_veg": True, "is_bestseller": True, "is_available": True, "calories": 430, "prep_time_mins": 8, "spice_level": "None", "image_url": "/static/images/rest-burger.jpg", "rating": 4.8},
        {"restaurant_id": "rest-smashcraft", "item_id": "item-sc-05", "name": "Salted Caramel Cold Brew Shake", "category": "Shakes", "description": "Thick vanilla bean gelato spun with single-origin cold brew espresso and house sea-salt caramel swirl.", "price": 219, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 390, "prep_time_mins": 5, "spice_level": "None", "image_url": "/static/images/rest-burger.jpg", "rating": 4.6},

        # Verde Fresh Bowls
        {"restaurant_id": "rest-verde-bowls", "item_id": "item-vb-01", "name": "Seared Salmon Avocado Poke Bowl", "category": "Signature Bowls", "description": "Sushi rice and baby kale topped with seared salmon, ripe avocado, edamame, pickled radish, and sesame ginger dressing.", "price": 449, "is_veg": False, "is_bestseller": True, "is_available": True, "calories": 520, "prep_time_mins": 11, "spice_level": "Mild", "image_url": "/static/images/hero-feast.jpg", "rating": 4.9},
        {"restaurant_id": "rest-verde-bowls", "item_id": "item-vb-02", "name": "Mediterranean Quinoa Falafel Bowl", "category": "Signature Bowls", "description": "Warm tri-color quinoa, crispy herb falafel, charred chickpeas, cucumber, pomegranate, hummus, and lemon tahini.", "price": 349, "is_veg": True, "is_bestseller": True, "is_available": True, "calories": 480, "prep_time_mins": 10, "spice_level": "None", "image_url": "/static/images/hero-feast.jpg", "rating": 4.8},
        {"restaurant_id": "rest-verde-bowls", "item_id": "item-vb-03", "name": "Harissa Grilled Chicken Bowl", "category": "Signature Bowls", "description": "High-protein smoked harissa chicken over wild brown rice with roasted sweet potato, feta, and herb yogurt.", "price": 389, "is_veg": False, "is_bestseller": False, "is_available": True, "calories": 550, "prep_time_mins": 12, "spice_level": "Medium", "image_url": "/static/images/hero-feast.jpg", "rating": 4.7},
        {"restaurant_id": "rest-verde-bowls", "item_id": "item-vb-04", "name": "Matcha Glow Green Smoothie", "category": "Smoothies", "description": "Ceremonial matcha, baby spinach, banana, pineapple, chia seeds, and chilled oat milk.", "price": 229, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 210, "prep_time_mins": 5, "spice_level": "None", "image_url": "/static/images/hero-feast.jpg", "rating": 4.7},
        {"restaurant_id": "rest-verde-bowls", "item_id": "item-vb-05", "name": "Crispy Chickpea & Feta Mezze", "category": "Sides", "description": "Whipped roasted garlic hummus crowned with spiced crispy chickpeas, olives, pomegranate, and warm pita.", "price": 249, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 320, "prep_time_mins": 7, "spice_level": "Mild", "image_url": "/static/images/hero-feast.jpg", "rating": 4.6},

        # Sugar & Ember Patisserie
        {"restaurant_id": "rest-sugar-ember", "item_id": "item-se-01", "name": "Warm Belgian Lava Cake", "category": "Warm Desserts", "description": "70% dark chocolate sponge with a luscious molten ganache center, served with Madagascar vanilla bean cream.", "price": 279, "is_veg": True, "is_bestseller": True, "is_available": True, "calories": 490, "prep_time_mins": 10, "spice_level": "None", "image_url": "/static/images/rest-dessert.jpg", "rating": 4.9},
        {"restaurant_id": "rest-sugar-ember", "item_id": "item-se-02", "name": "Classic Espresso Tiramisu", "category": "Chilled Cakes", "description": "Airy whipped mascarpone layered with savoiardi biscuits soaked in freshly pulled Arabica espresso and dark cocoa.", "price": 299, "is_veg": True, "is_bestseller": True, "is_available": True, "calories": 420, "prep_time_mins": 6, "spice_level": "None", "image_url": "/static/images/rest-dessert.jpg", "rating": 4.9},
        {"restaurant_id": "rest-sugar-ember", "item_id": "item-se-03", "name": "Artisan Macaron Box (6 pcs)", "category": "Gifting", "description": "Assortment of raspberry rose, pistachio, salted caramel, dark chocolate, lemon yuzu, and Madagascar vanilla macarons.", "price": 449, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 540, "prep_time_mins": 5, "spice_level": "None", "image_url": "/static/images/rest-dessert.jpg", "rating": 4.8},
        {"restaurant_id": "rest-sugar-ember", "item_id": "item-se-04", "name": "Basque Burnt Cheesecake Slice", "category": "Chilled Cakes", "description": "Caramelized top crust giving way to a velvety, ultra-creamy vanilla custard center.", "price": 329, "is_veg": True, "is_bestseller": True, "is_available": True, "calories": 460, "prep_time_mins": 5, "spice_level": "None", "image_url": "/static/images/rest-dessert.jpg", "rating": 4.8},
        {"restaurant_id": "rest-sugar-ember", "item_id": "item-se-05", "name": "Iced Hazelnut Mocha", "category": "Beverages", "description": "Double ristretto shot blended with roasted Piedmont hazelnut syrup, Dutch cocoa, and chilled silky milk.", "price": 199, "is_veg": True, "is_bestseller": False, "is_available": True, "calories": 220, "prep_time_mins": 5, "spice_level": "None", "image_url": "/static/images/rest-dessert.jpg", "rating": 4.7},
    ]

    for item in menu_items:
        item["created_at"] = ts(3000)
        item["updated_at"] = ts(60)

    orders = [
        {
            "order_id": "CB-1041",
            "customer_name": "Aarav Sharma",
            "customer_email": "aarav.sharma@example.com",
            "customer_phone": "+91 98765 43210",
            "delivery_address": "402 Palm Residency, Indiranagar, Bengaluru",
            "delivery_notes": "Ring the bell once and leave at the door.",
            "restaurant_id": "rest-royal-spice",
            "restaurant_name": "Royal Spice House",
            "items": [
                {"item_id": "item-rs-01", "name": "Hyderabadi Dum Chicken Biryani", "qty": 2, "unit_price": 349, "subtotal": 698, "is_veg": False},
                {"item_id": "item-rs-05", "name": "Garlic Truffle Butter Naan (2 pcs)", "qty": 1, "unit_price": 129, "subtotal": 129, "is_veg": True},
            ],
            "subtotal": 827,
            "delivery_fee": 35,
            "tax": 41.35,
            "discount": 165.4,
            "tip": 30,
            "promo_code": "CLOUDBITE20",
            "total": 767.95,
            "payment_method": "UPI",
            "status": "DELIVERED",
            "estimated_delivery_mins": 28,
            "status_history": [
                {"status": "PLACED", "timestamp": ts(165), "note": "Order received and validated."},
                {"status": "CONFIRMED", "timestamp": ts(162), "note": "Accepted by Royal Spice House kitchen."},
                {"status": "PREPARING", "timestamp": ts(155), "note": "Chefs are sealing your biryani handi."},
                {"status": "OUT_FOR_DELIVERY", "timestamp": ts(138), "note": "Rider Vikram is on the way."},
                {"status": "DELIVERED", "timestamp": ts(122), "note": "Delivered hot at your doorstep."},
            ],
            "created_at": ts(165),
            "updated_at": ts(122),
        },
        {
            "order_id": "CB-1042",
            "customer_name": "Meera Nair",
            "customer_email": "meera.nair@example.com",
            "customer_phone": "+91 99887 65432",
            "delivery_address": "18 Sea Breeze Apartments, Bandra West, Mumbai",
            "delivery_notes": "Call when reaching the main gate.",
            "restaurant_id": "rest-kyoto-zen",
            "restaurant_name": "Kyoto Zen Sushi",
            "items": [
                {"item_id": "item-kz-01", "name": "Signature Salmon Dragon Roll", "qty": 1, "unit_price": 599, "subtotal": 599, "is_veg": False},
                {"item_id": "item-kz-05", "name": "Steamed Sea Salt Edamame", "qty": 1, "unit_price": 219, "subtotal": 219, "is_veg": True},
            ],
            "subtotal": 818,
            "delivery_fee": 49,
            "tax": 40.9,
            "discount": 0,
            "tip": 40,
            "promo_code": "",
            "total": 947.9,
            "payment_method": "CARD",
            "status": "OUT_FOR_DELIVERY",
            "estimated_delivery_mins": 12,
            "status_history": [
                {"status": "PLACED", "timestamp": ts(34), "note": "Order received and validated."},
                {"status": "CONFIRMED", "timestamp": ts(31), "note": "Accepted by Kyoto Zen Sushi."},
                {"status": "PREPARING", "timestamp": ts(24), "note": "Fresh salmon roll being sliced to order."},
                {"status": "OUT_FOR_DELIVERY", "timestamp": ts(11), "note": "Chilled courier pack picked up."},
            ],
            "created_at": ts(34),
            "updated_at": ts(11),
        },
        {
            "order_id": "CB-1043",
            "customer_name": "Rohan Kulkarni",
            "customer_email": "rohan.k@example.com",
            "customer_phone": "+91 91234 56789",
            "delivery_address": "7th Floor, TechPark One, Koramangala, Bengaluru",
            "delivery_notes": "Deliver to reception desk.",
            "restaurant_id": "rest-napoli-fire",
            "restaurant_name": "Napoli Wood-Fired",
            "items": [
                {"item_id": "item-nf-01", "name": "Classic Margherita DOP", "qty": 1, "unit_price": 399, "subtotal": 399, "is_veg": True},
                {"item_id": "item-nf-04", "name": "Charred Garlic Herb Knots", "qty": 1, "unit_price": 199, "subtotal": 199, "is_veg": True},
            ],
            "subtotal": 598,
            "delivery_fee": 29,
            "tax": 29.9,
            "discount": 29,
            "tip": 0,
            "promo_code": "FREESHIP",
            "total": 627.9,
            "payment_method": "WALLET",
            "status": "PREPARING",
            "estimated_delivery_mins": 21,
            "status_history": [
                {"status": "PLACED", "timestamp": ts(14), "note": "Order received and validated."},
                {"status": "CONFIRMED", "timestamp": ts(11), "note": "Accepted by Napoli Wood-Fired."},
                {"status": "PREPARING", "timestamp": ts(7), "note": "Baking in the 485°C oak oven."},
            ],
            "created_at": ts(14),
            "updated_at": ts(7),
        },
        {
            "order_id": "CB-1044",
            "customer_name": "Ananya Verma",
            "customer_email": "ananya.verma@example.com",
            "customer_phone": "+91 98111 22334",
            "delivery_address": "25 Maple Courtyard, CyberHub, Gurugram",
            "delivery_notes": "Extra napkins please.",
            "restaurant_id": "rest-smashcraft",
            "restaurant_name": "SmashCraft Burgers",
            "items": [
                {"item_id": "item-sc-01", "name": "Double Cheddar Smash Burger", "qty": 1, "unit_price": 349, "subtotal": 349, "is_veg": False},
                {"item_id": "item-sc-04", "name": "Truffle Parmesan Fries", "qty": 1, "unit_price": 179, "subtotal": 179, "is_veg": True},
            ],
            "subtotal": 528,
            "delivery_fee": 25,
            "tax": 26.4,
            "discount": 100,
            "tip": 20,
            "promo_code": "WELCOME100",
            "total": 499.4,
            "payment_method": "UPI",
            "status": "PLACED",
            "estimated_delivery_mins": 24,
            "status_history": [
                {"status": "PLACED", "timestamp": ts(3), "note": "Order received and awaiting kitchen confirmation."},
            ],
            "created_at": ts(3),
            "updated_at": ts(3),
        },
    ]

    notifications = [
        {
            "notification_id": "sns-sim-001",
            "event_type": "ORDER_DELIVERED",
            "order_id": "CB-1041",
            "restaurant_id": "rest-royal-spice",
            "subject": "CloudBite Order #CB-1041 Delivered",
            "message": "Your order from Royal Spice House (₹767.95) has been delivered. Enjoy your meal!",
            "channel": "SIMULATED_SNS",
            "aws_message_id": "sim-msg-cb1041-deliv",
            "status": "SIMULATED",
            "timestamp": ts(122),
        },
        {
            "notification_id": "sns-sim-002",
            "event_type": "ORDER_OUT_FOR_DELIVERY",
            "order_id": "CB-1042",
            "restaurant_id": "rest-kyoto-zen",
            "subject": "CloudBite Order #CB-1042 Is On The Way",
            "message": "Rider picked up your order from Kyoto Zen Sushi. Estimated arrival: 12 mins.",
            "channel": "SIMULATED_SNS",
            "aws_message_id": "sim-msg-cb1042-ofd",
            "status": "SIMULATED",
            "timestamp": ts(11),
        },
        {
            "notification_id": "sns-sim-003",
            "event_type": "ORDER_PREPARING",
            "order_id": "CB-1043",
            "restaurant_id": "rest-napoli-fire",
            "subject": "CloudBite Order #CB-1043 Is Being Prepared",
            "message": "Napoli Wood-Fired is baking your Classic Margherita DOP in the wood-fired oven.",
            "channel": "SIMULATED_SNS",
            "aws_message_id": "sim-msg-cb1043-prep",
            "status": "SIMULATED",
            "timestamp": ts(7),
        },
        {
            "notification_id": "sns-sim-004",
            "event_type": "ORDER_PLACED",
            "order_id": "CB-1044",
            "restaurant_id": "rest-smashcraft",
            "subject": "CloudBite Order #CB-1044 Confirmed Receipt",
            "message": "New order placed by Ananya Verma at SmashCraft Burgers — Total ₹499.40 (UPI).",
            "channel": "SIMULATED_SNS",
            "aws_message_id": "sim-msg-cb1044-new",
            "status": "SIMULATED",
            "timestamp": ts(3),
        },
    ]

    return {
        "restaurants": restaurants,
        "menu": menu_items,
        "orders": orders,
        "notifications": notifications,
    }


# ---------------------------------------------------------------------------
# Data Store & AWS Integration Layer (Single-File Architecture)
# ---------------------------------------------------------------------------
class CloudBiteStore:
    """
    Unified data and notification layer supporting:
    - AWS Mode: DynamoDB + SNS using IAM / Boto3 default credential chain
    - Local Demo Mode: Thread-safe persistent JSON store + simulated SNS
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.mode = "LOCAL_DEMO"
        self.aws_reason = ""
        self.aws_account_hint = ""
        self.sns_enabled = False
        self.sns_reason = "SNS_TOPIC_ARN not configured."
        self.dynamodb = None
        self.sns_client = None
        self.restaurants_table = None
        self.menu_table = None
        self.orders_table = None
        self._local_data: Dict[str, Any] = {}

        self._initialize_backend()

    def _initialize_backend(self) -> None:
        if FORCE_LOCAL_DEMO:
            self.aws_reason = "FORCE_LOCAL_DEMO is enabled."
            logger.info("Starting CloudBite in LOCAL DEMO MODE (%s)", self.aws_reason)
            self._load_local_data()
            return

        boto_cfg = Config(
            region_name=AWS_REGION,
            connect_timeout=2,
            read_timeout=3,
            retries={"max_attempts": 1, "mode": "standard"},
        )

        try:
            # Default credential provider chain ONLY (IAM Instance Profile / Role / SSO).
            session = boto3.Session(region_name=AWS_REGION)
            credentials = session.get_credentials()
            if credentials is None:
                raise NoCredentialsError()

            sts_client = session.client("sts", config=boto_cfg)
            identity = sts_client.get_caller_identity()
            arn = identity.get("Arn", "")
            account = identity.get("Account", "")
            self.aws_account_hint = f"...{account[-4:]}" if len(account) >= 4 else "verified"
            logger.info("AWS identity verified via default credential chain: %s", arn)

            ddb = session.resource("dynamodb", config=boto_cfg)
            ddb_client = session.client("dynamodb", config=boto_cfg)

            # Verify required DynamoDB tables exist and are reachable
            for tbl_name in (FOOD_RESTAURANTS_TABLE, FOOD_MENU_TABLE, FOOD_ORDERS_TABLE):
                ddb_client.describe_table(TableName=tbl_name)

            self.dynamodb = ddb
            self.restaurants_table = ddb.Table(FOOD_RESTAURANTS_TABLE)
            self.menu_table = ddb.Table(FOOD_MENU_TABLE)
            self.orders_table = ddb.Table(FOOD_ORDERS_TABLE)
            self.mode = "AWS"
            self.aws_reason = f"Connected to DynamoDB in {AWS_REGION} via IAM role/profile."

            # Optional SNS setup in AWS mode
            if SNS_TOPIC_ARN:
                try:
                    self.sns_client = session.client("sns", config=boto_cfg)
                    self.sns_enabled = True
                    self.sns_reason = f"Publishing events to SNS topic in {AWS_REGION}."
                except (BotoCoreError, ClientError) as sns_exc:
                    self.sns_enabled = False
                    self.sns_reason = f"SNS unavailable ({type(sns_exc).__name__}); simulating locally."
            else:
                self.sns_reason = "SNS_TOPIC_ARN env var not set; simulating SNS events locally."

            # Load notification history buffer locally for the UI feed
            self._load_local_notifications_only()
            self._seed_aws_if_empty()
            logger.info("CloudBite running in AWS MODE (%s)", self.aws_reason)

        except (NoCredentialsError, PartialCredentialsError):
            self.mode = "LOCAL_DEMO"
            self.aws_reason = "No AWS IAM role or local credentials detected. Running safely in Local Demo Mode."
            self.sns_reason = "Simulated SNS notification pipeline active (Local Demo Mode)."
            logger.info(self.aws_reason)
            self._load_local_data()
        except ClientError as exc:
            err_code = exc.response.get("Error", {}).get("Code", "ClientError")
            self.mode = "LOCAL_DEMO"
            self.aws_reason = f"AWS DynamoDB check returned {err_code}; falling back to Local Demo Mode."
            self.sns_reason = "Simulated SNS notification pipeline active (Local Demo Mode)."
            logger.warning("%s (%s)", self.aws_reason, exc)
            self._load_local_data()
        except (BotoCoreError, Exception) as exc:
            self.mode = "LOCAL_DEMO"
            self.aws_reason = f"AWS unavailable ({type(exc).__name__}); falling back to Local Demo Mode."
            self.sns_reason = "Simulated SNS notification pipeline active (Local Demo Mode)."
            logger.warning("%s (%s)", self.aws_reason, exc)
            self._load_local_data()

    def _load_local_notifications_only(self) -> None:
        self._local_data = {"notifications": []}
        if DEMO_DATA_FILE.exists():
            try:
                saved = json.loads(DEMO_DATA_FILE.read_text(encoding="utf-8"))
                if isinstance(saved.get("notifications"), list):
                    self._local_data["notifications"] = saved["notifications"][:100]
            except Exception:
                self._local_data["notifications"] = []

    def _load_local_data(self) -> None:
        with self._lock:
            if DEMO_DATA_FILE.exists():
                try:
                    data = json.loads(DEMO_DATA_FILE.read_text(encoding="utf-8"))
                    if all(k in data for k in ("restaurants", "menu", "orders", "notifications")):
                        self._local_data = data
                        return
                except Exception as exc:
                    logger.warning("Could not parse %s (%s); regenerating seed data.", DEMO_DATA_FILE, exc)
            self._local_data = build_seed_data()
            self._save_local_data()

    def _save_local_data(self) -> None:
        with self._lock:
            DEMO_DATA_FILE.write_text(
                json.dumps(self._local_data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

    def _seed_aws_if_empty(self) -> None:
        """Seed DynamoDB restaurant/menu tables once if they are completely empty."""
        try:
            existing = self.restaurants_table.scan(Limit=1).get("Items", [])
            if existing:
                return
            seed = build_seed_data()
            with self.restaurants_table.batch_writer() as batch:
                for r in seed["restaurants"]:
                    batch.put_item(Item=to_dynamo_value(r))
            with self.menu_table.batch_writer() as batch:
                for m in seed["menu"]:
                    batch.put_item(Item=to_dynamo_value(m))
            with self.orders_table.batch_writer() as batch:
                for o in seed["orders"]:
                    batch.put_item(Item=to_dynamo_value(o))
            logger.info("Seeded empty DynamoDB tables with initial CloudBite sample data.")
        except (BotoCoreError, ClientError) as exc:
            logger.warning("Skipping automatic DynamoDB seed: %s", exc)

    def _scan_all(self, table) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        resp = table.scan()
        items.extend(resp.get("Items", []))
        while "LastEvaluatedKey" in resp:
            resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
            items.extend(resp.get("Items", []))
        return [to_float_json(item) for item in items]

    def reset_demo_data(self) -> Dict[str, Any]:
        if self.mode != "LOCAL_DEMO":
            raise RuntimeError("Demo reset is only allowed in LOCAL_DEMO mode.")
        with self._lock:
            self._local_data = build_seed_data()
            self._save_local_data()
            return self.get_stats()

    # -------------------- Status / Diagnostics --------------------
    def get_system_info(self) -> Dict[str, Any]:
        restaurants = self.list_restaurants()
        menu = self.list_menu()
        orders = self.list_orders()
        return {
            "status": "ok",
            "app_name": "CloudBite",
            "mode": self.mode,
            "mode_label": "AWS Connected" if self.mode == "AWS" else "Local Demo Mode",
            "aws_region": AWS_REGION,
            "aws_reason": self.aws_reason,
            "aws_account_hint": self.aws_account_hint or None,
            "auth_method": "IAM Instance Profile / Boto3 Default Credential Chain" if self.mode == "AWS" else "Local Demo Fallback (No Static Keys)",
            "tables": {
                "restaurants": FOOD_RESTAURANTS_TABLE,
                "menu": FOOD_MENU_TABLE,
                "orders": FOOD_ORDERS_TABLE,
            },
            "sns": {
                "enabled": self.sns_enabled,
                "topic_configured": bool(SNS_TOPIC_ARN),
                "topic_arn_masked": (SNS_TOPIC_ARN[:28] + "…" + SNS_TOPIC_ARN[-10:]) if len(SNS_TOPIC_ARN) > 40 else (SNS_TOPIC_ARN or None),
                "status_message": self.sns_reason,
            },
            "ec2_ready": True,
            "counts": {
                "restaurants": len(restaurants),
                "menu_items": len(menu),
                "orders": len(orders),
                "notifications": len(self._local_data.get("notifications", [])),
            },
            "timestamp": utc_now_iso(),
        }

    def get_stats(self) -> Dict[str, Any]:
        restaurants = self.list_restaurants()
        menu = self.list_menu()
        orders = self.list_orders()
        notifs = self.list_notifications(limit=200)

        active_statuses = {"PLACED", "CONFIRMED", "PREPARING", "OUT_FOR_DELIVERY"}
        active_orders = [o for o in orders if o.get("status") in active_statuses]
        delivered_orders = [o for o in orders if o.get("status") == "DELIVERED"]
        valid_revenue_orders = [o for o in orders if o.get("status") != "CANCELLED"]
        total_revenue = round(sum(float(o.get("total", 0)) for o in valid_revenue_orders), 2)

        return {
            "total_restaurants": len(restaurants),
            "open_restaurants": sum(1 for r in restaurants if r.get("is_open", True)),
            "total_menu_items": len(menu),
            "available_menu_items": sum(1 for m in menu if m.get("is_available", True)),
            "total_orders": len(orders),
            "active_orders": len(active_orders),
            "delivered_orders": len(delivered_orders),
            "cancelled_orders": sum(1 for o in orders if o.get("status") == "CANCELLED"),
            "total_revenue": total_revenue,
            "sns_notifications_sent": len(notifs),
            "mode": self.mode,
        }

    # -------------------- Restaurants CRUD --------------------
    def list_restaurants(self) -> List[Dict[str, Any]]:
        if self.mode == "AWS":
            items = self._scan_all(self.restaurants_table)
        else:
            with self._lock:
                items = copy.deepcopy(self._local_data.get("restaurants", []))
        items.sort(key=lambda r: (-int(bool(r.get("featured", False))), -float(r.get("rating", 0)), r.get("name", "")))
        return items

    def get_restaurant(self, restaurant_id: str) -> Optional[Dict[str, Any]]:
        if self.mode == "AWS":
            resp = self.restaurants_table.get_item(Key={"restaurant_id": restaurant_id})
            item = resp.get("Item")
            return to_float_json(item) if item else None
        with self._lock:
            for r in self._local_data.get("restaurants", []):
                if r.get("restaurant_id") == restaurant_id:
                    return copy.deepcopy(r)
        return None

    def create_restaurant(self, data: Dict[str, Any]) -> Dict[str, Any]:
        now = utc_now_iso()
        restaurant_id = safe_str(data.get("restaurant_id"), 60) or slugify_id("rest", data["name"])
        record = {**data, "restaurant_id": restaurant_id, "created_at": now, "updated_at": now}
        if self.mode == "AWS":
            self.restaurants_table.put_item(Item=to_dynamo_value(record))
        else:
            with self._lock:
                self._local_data["restaurants"].append(record)
                self._save_local_data()
        return copy.deepcopy(record)

    def update_restaurant(self, restaurant_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        existing = self.get_restaurant(restaurant_id)
        if not existing:
            return None
        merged = {**existing, **updates, "restaurant_id": restaurant_id, "updated_at": utc_now_iso()}
        if self.mode == "AWS":
            self.restaurants_table.put_item(Item=to_dynamo_value(merged))
        else:
            with self._lock:
                for idx, r in enumerate(self._local_data["restaurants"]):
                    if r.get("restaurant_id") == restaurant_id:
                        self._local_data["restaurants"][idx] = merged
                        break
                self._save_local_data()
        return copy.deepcopy(merged)

    def delete_restaurant(self, restaurant_id: str) -> bool:
        existing = self.get_restaurant(restaurant_id)
        if not existing:
            return False
        if self.mode == "AWS":
            # Cascade delete associated menu items
            menu_items = self.list_menu(restaurant_id=restaurant_id)
            with self.menu_table.batch_writer() as batch:
                for item in menu_items:
                    batch.delete_item(Key={"restaurant_id": restaurant_id, "item_id": item["item_id"]})
            self.restaurants_table.delete_item(Key={"restaurant_id": restaurant_id})
        else:
            with self._lock:
                self._local_data["restaurants"] = [
                    r for r in self._local_data["restaurants"] if r.get("restaurant_id") != restaurant_id
                ]
                self._local_data["menu"] = [
                    m for m in self._local_data["menu"] if m.get("restaurant_id") != restaurant_id
                ]
                self._save_local_data()
        return True

    # -------------------- Menu CRUD --------------------
    def list_menu(self, restaurant_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if self.mode == "AWS":
            if restaurant_id:
                resp = self.menu_table.query(
                    KeyConditionExpression=Key("restaurant_id").eq(restaurant_id)
                )
                items = [to_float_json(i) for i in resp.get("Items", [])]
            else:
                items = self._scan_all(self.menu_table)
        else:
            with self._lock:
                all_items = self._local_data.get("menu", [])
                if restaurant_id:
                    items = [copy.deepcopy(m) for m in all_items if m.get("restaurant_id") == restaurant_id]
                else:
                    items = copy.deepcopy(all_items)
        items.sort(key=lambda m: (m.get("category", ""), -int(bool(m.get("is_bestseller", False))), m.get("name", "")))
        return items

    def get_menu_item(self, restaurant_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        if self.mode == "AWS":
            resp = self.menu_table.get_item(Key={"restaurant_id": restaurant_id, "item_id": item_id})
            item = resp.get("Item")
            return to_float_json(item) if item else None
        with self._lock:
            for m in self._local_data.get("menu", []):
                if m.get("restaurant_id") == restaurant_id and m.get("item_id") == item_id:
                    return copy.deepcopy(m)
        return None

    def create_menu_item(self, restaurant_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        now = utc_now_iso()
        item_id = safe_str(data.get("item_id"), 60) or slugify_id("item", data["name"])
        record = {
            **data,
            "restaurant_id": restaurant_id,
            "item_id": item_id,
            "created_at": now,
            "updated_at": now,
        }
        if self.mode == "AWS":
            self.menu_table.put_item(Item=to_dynamo_value(record))
        else:
            with self._lock:
                self._local_data["menu"].append(record)
                self._save_local_data()
        return copy.deepcopy(record)

    def update_menu_item(self, restaurant_id: str, item_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        existing = self.get_menu_item(restaurant_id, item_id)
        if not existing:
            return None
        merged = {
            **existing,
            **updates,
            "restaurant_id": restaurant_id,
            "item_id": item_id,
            "updated_at": utc_now_iso(),
        }
        if self.mode == "AWS":
            self.menu_table.put_item(Item=to_dynamo_value(merged))
        else:
            with self._lock:
                for idx, m in enumerate(self._local_data["menu"]):
                    if m.get("restaurant_id") == restaurant_id and m.get("item_id") == item_id:
                        self._local_data["menu"][idx] = merged
                        break
                self._save_local_data()
        return copy.deepcopy(merged)

    def delete_menu_item(self, restaurant_id: str, item_id: str) -> bool:
        existing = self.get_menu_item(restaurant_id, item_id)
        if not existing:
            return False
        if self.mode == "AWS":
            self.menu_table.delete_item(Key={"restaurant_id": restaurant_id, "item_id": item_id})
        else:
            with self._lock:
                self._local_data["menu"] = [
                    m for m in self._local_data["menu"]
                    if not (m.get("restaurant_id") == restaurant_id and m.get("item_id") == item_id)
                ]
                self._save_local_data()
        return True

    # -------------------- Orders CRUD --------------------
    def list_orders(self) -> List[Dict[str, Any]]:
        if self.mode == "AWS":
            items = self._scan_all(self.orders_table)
        else:
            with self._lock:
                items = copy.deepcopy(self._local_data.get("orders", []))
        items.sort(key=lambda o: o.get("created_at", ""), reverse=True)
        return items

    def get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        if self.mode == "AWS":
            resp = self.orders_table.get_item(Key={"order_id": order_id})
            item = resp.get("Item")
            return to_float_json(item) if item else None
        with self._lock:
            for o in self._local_data.get("orders", []):
                if o.get("order_id") == order_id:
                    return copy.deepcopy(o)
        return None

    def next_order_id(self) -> str:
        existing_ids = {o.get("order_id", "") for o in self.list_orders()}
        max_num = 1044
        for oid in existing_ids:
            match = re.match(r"^CB-(\d+)$", oid)
            if match:
                max_num = max(max_num, int(match.group(1)))
        candidate = f"CB-{max_num + 1}"
        if candidate in existing_ids:
            return f"CB-{uuid.uuid4().hex[:6].upper()}"
        return candidate

    def save_order(self, order: Dict[str, Any]) -> Dict[str, Any]:
        if self.mode == "AWS":
            self.orders_table.put_item(Item=to_dynamo_value(order))
        else:
            with self._lock:
                found = False
                for idx, o in enumerate(self._local_data["orders"]):
                    if o.get("order_id") == order.get("order_id"):
                        self._local_data["orders"][idx] = order
                        found = True
                        break
                if not found:
                    self._local_data["orders"].insert(0, order)
                self._save_local_data()
        return copy.deepcopy(order)

    def delete_order(self, order_id: str) -> bool:
        existing = self.get_order(order_id)
        if not existing:
            return False
        if self.mode == "AWS":
            self.orders_table.delete_item(Key={"order_id": order_id})
        else:
            with self._lock:
                self._local_data["orders"] = [
                    o for o in self._local_data["orders"] if o.get("order_id") != order_id
                ]
                self._save_local_data()
        return True

    # -------------------- SNS Notifications --------------------
    def list_notifications(self, order_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            items = copy.deepcopy(self._local_data.get("notifications", []))
        if order_id:
            items = [n for n in items if n.get("order_id") == order_id]
        items.sort(key=lambda n: n.get("timestamp", ""), reverse=True)
        return items[:limit]

    def publish_notification(
        self,
        event_type: str,
        subject: str,
        message: str,
        order_id: str = "",
        restaurant_id: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        notif_id = f"sns-{uuid.uuid4().hex[:8]}"
        channel = "SIMULATED_SNS"
        status = "SIMULATED"
        aws_message_id = f"sim-{uuid.uuid4().hex[:12]}"

        payload = {
            "event_type": event_type,
            "order_id": order_id,
            "restaurant_id": restaurant_id,
            "subject": subject,
            "message": message,
            "metadata": metadata or {},
            "timestamp": now,
        }

        if self.mode == "AWS" and self.sns_enabled and self.sns_client and SNS_TOPIC_ARN:
            try:
                attrs = {
                    "event_type": {"DataType": "String", "StringValue": event_type},
                }
                if order_id:
                    attrs["order_id"] = {"DataType": "String", "StringValue": order_id}
                if restaurant_id:
                    attrs["restaurant_id"] = {"DataType": "String", "StringValue": restaurant_id}

                resp = self.sns_client.publish(
                    TopicArn=SNS_TOPIC_ARN,
                    Subject=subject[:99],
                    Message=f"{message}\n\n---\nEvent Details: {json.dumps(payload)}",
                    MessageAttributes=attrs,
                )
                aws_message_id = resp.get("MessageId", aws_message_id)
                channel = "AWS_SNS"
                status = "PUBLISHED"
                logger.info("Published SNS notification %s for %s", aws_message_id, event_type)
            except (BotoCoreError, ClientError) as exc:
                logger.warning("SNS publish failed (%s); logging locally as fallback.", exc)
                status = "FALLBACK_SIMULATED"
                channel = "SIMULATED_SNS"

        record = {
            "notification_id": notif_id,
            "event_type": event_type,
            "order_id": order_id,
            "restaurant_id": restaurant_id,
            "subject": subject,
            "message": message,
            "channel": channel,
            "aws_message_id": aws_message_id,
            "status": status,
            "timestamp": now,
        }

        with self._lock:
            self._local_data.setdefault("notifications", []).insert(0, record)
            self._local_data["notifications"] = self._local_data["notifications"][:150]
            if self.mode == "LOCAL_DEMO":
                self._save_local_data()
            else:
                try:
                    DEMO_DATA_FILE.write_text(
                        json.dumps({"notifications": self._local_data["notifications"]}, indent=2),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
        return record


store = CloudBiteStore()

# ---------------------------------------------------------------------------
# Template Context & Error Handlers
# ---------------------------------------------------------------------------
@app.context_processor
def inject_platform_context() -> Dict[str, Any]:
    return {
        "app_name": "CloudBite",
        "app_mode": store.mode,
        "app_mode_label": "AWS Connected" if store.mode == "AWS" else "Local Demo Mode",
        "aws_region": AWS_REGION,
        "sns_enabled": store.sns_enabled,
        "promo_codes": [
            {"code": p["code"], "description": p["description"]}
            for p in PROMO_CODES.values()
        ],
    }


@app.errorhandler(400)
def handle_bad_request(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": getattr(err, "description", "Bad request.")}), 400
    return render_template("index.html"), 400


@app.errorhandler(404)
def handle_not_found(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": getattr(err, "description", "Resource not found.")}), 404
    return render_template("index.html"), 404


@app.errorhandler(500)
def handle_server_error(err):
    logger.exception("Unhandled server error: %s", err)
    if request.path.startswith("/api/"):
        return jsonify({"error": "An internal server error occurred."}), 500
    return render_template("index.html"), 500


# ---------------------------------------------------------------------------
# HTML Page Routes
# ---------------------------------------------------------------------------
@app.route("/")
def index_page():
    return render_template("index.html")


@app.route("/restaurant/<restaurant_id>")
def restaurant_page(restaurant_id: str):
    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        abort(404, description="Restaurant not found.")
    return render_template("restaurant.html", restaurant=restaurant)


@app.route("/orders")
def orders_page():
    return render_template("orders.html")


@app.route("/admin")
def admin_page():
    return render_template("admin.html")


# ---------------------------------------------------------------------------
# REST API: Health & Dashboard Stats
# ---------------------------------------------------------------------------
@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify(store.get_system_info())


@app.route("/api/stats", methods=["GET"])
def api_stats():
    return jsonify(store.get_stats())


@app.route("/api/demo/reset", methods=["POST"])
def api_demo_reset():
    if store.mode != "LOCAL_DEMO":
        return jsonify({"error": "Reset is disabled when connected to live AWS DynamoDB."}), 403
    stats = store.reset_demo_data()
    return jsonify({"message": "Local demo data restored to defaults.", "stats": stats})


# ---------------------------------------------------------------------------
# REST API: Restaurants CRUD
# ---------------------------------------------------------------------------
def _validate_restaurant_payload(payload: Dict[str, Any], partial: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(payload, dict):
        return None, "Request body must be a JSON object."

    data: Dict[str, Any] = {}
    if not partial or "name" in payload:
        name = safe_str(payload.get("name"), 100)
        if len(name) < 2:
            return None, "Restaurant name must be at least 2 characters."
        data["name"] = name

    if not partial or "cuisine" in payload:
        cuisine = safe_str(payload.get("cuisine"), 60)
        if len(cuisine) < 2:
            return None, "Cuisine type is required."
        data["cuisine"] = cuisine

    if not partial or "tagline" in payload:
        data["tagline"] = safe_str(payload.get("tagline"), 160) or "Freshly crafted dishes delivered warm."

    if not partial or "description" in payload:
        data["description"] = safe_str(payload.get("description"), 500) or data.get("tagline", "")

    if not partial or "address" in payload:
        data["address"] = safe_str(payload.get("address"), 200) or "City Center"

    if not partial or "price_tier" in payload:
        tier = safe_str(payload.get("price_tier"), 10) or "₹₹"
        data["price_tier"] = tier if tier in {"₹", "₹₹", "₹₹₹"} else "₹₹"

    numeric_fields = [
        ("rating", 1.0, 5.0, 4.5, float),
        ("review_count", 0, 500000, 100, int),
        ("delivery_time_mins", 10, 120, 28, int),
        ("delivery_fee", 0, 500, 29, float),
        ("min_order", 0, 5000, 199, float),
    ]
    for field, low, high, default_val, cast_type in numeric_fields:
        if not partial or field in payload:
            try:
                raw = payload.get(field, default_val)
                val = float(to_decimal(raw, Decimal(str(default_val))))
                if val < low or val > high:
                    return None, f"{field} must be between {low} and {high}."
                data[field] = cast_type(val)
            except ValueError as exc:
                return None, str(exc)

    if not partial or "image_url" in payload:
        img = safe_str(payload.get("image_url"), 300)
        if img and not is_valid_image_url(img):
            return None, "Image URL must be a valid relative path or http(s) URL."
        data["image_url"] = img or pick_default_image(data.get("cuisine", ""))

    if not partial or "is_open" in payload:
        data["is_open"] = parse_bool(payload.get("is_open"), True)

    if not partial or "featured" in payload:
        data["featured"] = parse_bool(payload.get("featured"), False)

    if not partial or "tags" in payload:
        raw_tags = payload.get("tags", [])
        if isinstance(raw_tags, str):
            tags = [t.strip() for t in raw_tags.split(",") if t.strip()][:8]
        elif isinstance(raw_tags, list):
            tags = [safe_str(t, 40) for t in raw_tags if safe_str(t, 40)][:8]
        else:
            tags = []
        data["tags"] = tags

    return data, None


@app.route("/api/restaurants", methods=["GET"])
def api_list_restaurants():
    q = (request.args.get("q") or "").strip().lower()
    cuisine = (request.args.get("cuisine") or "").strip().lower()
    featured = (request.args.get("featured") or "").strip().lower() in {"1", "true", "yes"}
    open_only = (request.args.get("open_only") or "").strip().lower() in {"1", "true", "yes"}
    sort_by = (request.args.get("sort") or "featured").strip().lower()

    restaurants = store.list_restaurants()
    all_menu = store.list_menu()
    menu_by_rest: Dict[str, List[Dict[str, Any]]] = {}
    for item in all_menu:
        menu_by_rest.setdefault(item.get("restaurant_id", ""), []).append(item)

    filtered: List[Dict[str, Any]] = []
    for r in restaurants:
        rid = r.get("restaurant_id", "")
        r_menu = menu_by_rest.get(rid, [])
        if cuisine and cuisine != "all" and r.get("cuisine", "").lower() != cuisine:
            continue
        if featured and not r.get("featured", False):
            continue
        if open_only and not r.get("is_open", True):
            continue
        if q:
            haystack = " ".join([
                r.get("name", ""),
                r.get("cuisine", ""),
                r.get("tagline", ""),
                " ".join(r.get("tags", [])),
                " ".join(m.get("name", "") for m in r_menu),
            ]).lower()
            if q not in haystack:
                continue

        enriched = dict(r)
        enriched["menu_count"] = len(r_menu)
        enriched["has_veg"] = any(m.get("is_veg") for m in r_menu)
        filtered.append(enriched)

    if sort_by == "rating":
        filtered.sort(key=lambda r: (-float(r.get("rating", 0)), r.get("name", "")))
    elif sort_by == "delivery_time":
        filtered.sort(key=lambda r: (int(r.get("delivery_time_mins", 99)), -float(r.get("rating", 0))))
    elif sort_by == "delivery_fee":
        filtered.sort(key=lambda r: (float(r.get("delivery_fee", 999)), -float(r.get("rating", 0))))
    elif sort_by == "name":
        filtered.sort(key=lambda r: r.get("name", "").lower())

    cuisines = sorted({r.get("cuisine", "") for r in restaurants if r.get("cuisine")})
    return jsonify({
        "restaurants": filtered,
        "cuisines": cuisines,
        "total": len(filtered),
        "mode": store.mode,
    })


@app.route("/api/restaurants/<restaurant_id>", methods=["GET"])
def api_get_restaurant(restaurant_id: str):
    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        return jsonify({"error": "Restaurant not found."}), 404
    menu = store.list_menu(restaurant_id=restaurant_id)
    categories = sorted({m.get("category", "Specials") for m in menu})
    return jsonify({
        "restaurant": restaurant,
        "menu": menu,
        "categories": categories,
        "mode": store.mode,
    })


@app.route("/api/restaurants", methods=["POST"])
def api_create_restaurant():
    payload = request.get_json(silent=True)
    cleaned, err = _validate_restaurant_payload(payload, partial=False)
    if err:
        return jsonify({"error": err}), 400
    created = store.create_restaurant(cleaned)
    return jsonify({"message": "Restaurant created successfully.", "restaurant": created}), 201


@app.route("/api/restaurants/<restaurant_id>", methods=["PUT", "PATCH"])
def api_update_restaurant(restaurant_id: str):
    payload = request.get_json(silent=True)
    cleaned, err = _validate_restaurant_payload(payload, partial=True)
    if err:
        return jsonify({"error": err}), 400
    updated = store.update_restaurant(restaurant_id, cleaned)
    if not updated:
        return jsonify({"error": "Restaurant not found."}), 404
    return jsonify({"message": "Restaurant updated successfully.", "restaurant": updated})


@app.route("/api/restaurants/<restaurant_id>", methods=["DELETE"])
def api_delete_restaurant(restaurant_id: str):
    deleted = store.delete_restaurant(restaurant_id)
    if not deleted:
        return jsonify({"error": "Restaurant not found."}), 404
    return jsonify({"message": "Restaurant and its menu items deleted successfully."})


# ---------------------------------------------------------------------------
# REST API: Menu CRUD
# ---------------------------------------------------------------------------
def _validate_menu_payload(payload: Dict[str, Any], restaurant: Dict[str, Any], partial: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(payload, dict):
        return None, "Request body must be a JSON object."

    data: Dict[str, Any] = {}
    if not partial or "name" in payload:
        name = safe_str(payload.get("name"), 120)
        if len(name) < 2:
            return None, "Dish name must be at least 2 characters."
        data["name"] = name

    if not partial or "category" in payload:
        data["category"] = safe_str(payload.get("category"), 60) or "Signature Dishes"

    if not partial or "description" in payload:
        data["description"] = safe_str(payload.get("description"), 400) or "Prepared fresh to order."

    if not partial or "price" in payload:
        try:
            price = float(to_decimal(payload.get("price")))
            if price <= 0 or price > 50000:
                return None, "Price must be between ₹1 and ₹50,000."
            data["price"] = price
        except ValueError as exc:
            return None, str(exc)

    if not partial or "calories" in payload:
        try:
            cals = int(to_decimal(payload.get("calories", 380), Decimal("380")))
            data["calories"] = max(0, min(cals, 5000))
        except ValueError as exc:
            return None, str(exc)

    if not partial or "prep_time_mins" in payload:
        try:
            prep = int(to_decimal(payload.get("prep_time_mins", 15), Decimal("15")))
            data["prep_time_mins"] = max(1, min(prep, 120))
        except ValueError as exc:
            return None, str(exc)

    if not partial or "rating" in payload:
        try:
            rating = float(to_decimal(payload.get("rating", 4.6), Decimal("4.6")))
            data["rating"] = max(1.0, min(rating, 5.0))
        except ValueError as exc:
            return None, str(exc)

    if not partial or "spice_level" in payload:
        spice = safe_str(payload.get("spice_level"), 20) or "None"
        data["spice_level"] = spice if spice in SPICE_LEVELS else "None"

    if not partial or "is_veg" in payload:
        data["is_veg"] = parse_bool(payload.get("is_veg"), True)

    if not partial or "is_bestseller" in payload:
        data["is_bestseller"] = parse_bool(payload.get("is_bestseller"), False)

    if not partial or "is_available" in payload:
        data["is_available"] = parse_bool(payload.get("is_available"), True)

    if not partial or "image_url" in payload:
        img = safe_str(payload.get("image_url"), 300)
        if img and not is_valid_image_url(img):
            return None, "Image URL must be a valid relative path or http(s) URL."
        data["image_url"] = img or restaurant.get("image_url") or pick_default_image(restaurant.get("cuisine", ""))

    return data, None


@app.route("/api/menu", methods=["GET"])
def api_list_all_menu():
    restaurant_id = (request.args.get("restaurant_id") or "").strip() or None
    q = (request.args.get("q") or "").strip().lower()
    category = (request.args.get("category") or "").strip().lower()
    veg_only = (request.args.get("veg_only") or "").strip().lower() in {"1", "true", "yes"}
    bestseller = (request.args.get("bestseller") or "").strip().lower() in {"1", "true", "yes"}

    items = store.list_menu(restaurant_id=restaurant_id)
    rest_map = {r["restaurant_id"]: r for r in store.list_restaurants()}

    result = []
    for m in items:
        if category and category != "all" and m.get("category", "").lower() != category:
            continue
        if veg_only and not m.get("is_veg", False):
            continue
        if bestseller and not m.get("is_bestseller", False):
            continue
        if q:
            rest_name = rest_map.get(m.get("restaurant_id", ""), {}).get("name", "")
            hay = f"{m.get('name', '')} {m.get('description', '')} {m.get('category', '')} {rest_name}".lower()
            if q not in hay:
                continue
        enriched = dict(m)
        rest = rest_map.get(m.get("restaurant_id", ""), {})
        enriched["restaurant_name"] = rest.get("name", "Partner Kitchen")
        enriched["delivery_time_mins"] = rest.get("delivery_time_mins", 25)
        result.append(enriched)

    return jsonify({"items": result, "total": len(result), "mode": store.mode})


@app.route("/api/restaurants/<restaurant_id>/menu", methods=["GET"])
def api_list_restaurant_menu(restaurant_id: str):
    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        return jsonify({"error": "Restaurant not found."}), 404

    q = (request.args.get("q") or "").strip().lower()
    category = (request.args.get("category") or "").strip().lower()
    veg_only = (request.args.get("veg_only") or "").strip().lower() in {"1", "true", "yes"}

    items = store.list_menu(restaurant_id=restaurant_id)
    filtered = []
    for m in items:
        if category and category != "all" and m.get("category", "").lower() != category:
            continue
        if veg_only and not m.get("is_veg", False):
            continue
        if q and q not in f"{m.get('name', '')} {m.get('description', '')} {m.get('category', '')}".lower():
            continue
        filtered.append(m)

    categories = sorted({m.get("category", "Specials") for m in items})
    return jsonify({
        "restaurant": restaurant,
        "items": filtered,
        "categories": categories,
        "total": len(filtered),
    })


@app.route("/api/restaurants/<restaurant_id>/menu", methods=["POST"])
def api_create_menu_item(restaurant_id: str):
    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        return jsonify({"error": "Restaurant not found."}), 404
    payload = request.get_json(silent=True)
    cleaned, err = _validate_menu_payload(payload, restaurant, partial=False)
    if err:
        return jsonify({"error": err}), 400
    created = store.create_menu_item(restaurant_id, cleaned)
    return jsonify({"message": "Menu item added successfully.", "item": created}), 201


@app.route("/api/restaurants/<restaurant_id>/menu/<item_id>", methods=["PUT", "PATCH"])
def api_update_menu_item(restaurant_id: str, item_id: str):
    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        return jsonify({"error": "Restaurant not found."}), 404
    payload = request.get_json(silent=True)
    cleaned, err = _validate_menu_payload(payload, restaurant, partial=True)
    if err:
        return jsonify({"error": err}), 400
    updated = store.update_menu_item(restaurant_id, item_id, cleaned)
    if not updated:
        return jsonify({"error": "Menu item not found."}), 404
    return jsonify({"message": "Menu item updated successfully.", "item": updated})


@app.route("/api/restaurants/<restaurant_id>/menu/<item_id>", methods=["DELETE"])
def api_delete_menu_item(restaurant_id: str, item_id: str):
    deleted = store.delete_menu_item(restaurant_id, item_id)
    if not deleted:
        return jsonify({"error": "Menu item not found."}), 404
    return jsonify({"message": "Menu item deleted successfully."})


# ---------------------------------------------------------------------------
# REST API: Promo Validation
# ---------------------------------------------------------------------------
@app.route("/api/promos/validate", methods=["POST"])
def api_validate_promo():
    payload = request.get_json(silent=True) or {}
    code = safe_str(payload.get("code"), 30).upper()
    restaurant_id = safe_str(payload.get("restaurant_id"), 60)
    try:
        subtotal = to_decimal(payload.get("subtotal", 0), Decimal("0"))
    except ValueError:
        return jsonify({"error": "Invalid subtotal value."}), 400

    delivery_fee = Decimal("29.00")
    if restaurant_id:
        rest = store.get_restaurant(restaurant_id)
        if rest:
            delivery_fee = to_decimal(rest.get("delivery_fee", 29), Decimal("29"))

    discount, promo_info, err = calculate_promo_discount(code, subtotal, delivery_fee)
    if err:
        return jsonify({"valid": False, "error": err}), 400
    return jsonify({"valid": True, "promo": promo_info, "discount": float(discount)})


# ---------------------------------------------------------------------------
# REST API: Orders CRUD & SNS-Triggered Lifecycle
# ---------------------------------------------------------------------------
@app.route("/api/orders", methods=["GET"])
def api_list_orders():
    status = (request.args.get("status") or "").strip().upper()
    q = (request.args.get("q") or "").strip().lower()

    orders = store.list_orders()
    if status and status != "ALL":
        orders = [o for o in orders if o.get("status", "").upper() == status]
    if q:
        orders = [
            o for o in orders
            if q in " ".join([
                o.get("order_id", ""),
                o.get("customer_name", ""),
                o.get("customer_email", ""),
                o.get("restaurant_name", ""),
                o.get("status", ""),
            ]).lower()
        ]
    return jsonify({"orders": orders, "total": len(orders), "mode": store.mode})


@app.route("/api/orders/<order_id>", methods=["GET"])
def api_get_order(order_id: str):
    order = store.get_order(order_id)
    if not order:
        return jsonify({"error": "Order not found."}), 404
    notifs = store.list_notifications(order_id=order_id, limit=25)
    return jsonify({
        "order": order,
        "notifications": notifs,
        "allowed_transitions": VALID_TRANSITIONS.get(order.get("status", ""), []),
        "mode": store.mode,
    })


@app.route("/api/orders", methods=["POST"])
def api_create_order():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object."}), 400

    customer_name = safe_str(payload.get("customer_name"), 100)
    customer_email = safe_str(payload.get("customer_email"), 120)
    customer_phone = safe_str(payload.get("customer_phone"), 24)
    delivery_address = safe_str(payload.get("delivery_address"), 300)
    delivery_notes = safe_str(payload.get("delivery_notes"), 250)
    restaurant_id = safe_str(payload.get("restaurant_id"), 60)
    payment_method = safe_str(payload.get("payment_method"), 20).upper() or "UPI"
    promo_code = safe_str(payload.get("promo_code"), 30).upper()
    raw_items = payload.get("items")

    if len(customer_name) < 2:
        return jsonify({"error": "Please enter your full name."}), 400
    if not EMAIL_RE.match(customer_email):
        return jsonify({"error": "Please enter a valid email address."}), 400
    if not PHONE_RE.match(customer_phone):
        return jsonify({"error": "Please enter a valid phone number."}), 400
    if len(delivery_address) < 8:
        return jsonify({"error": "Please enter a complete delivery address."}), 400
    if payment_method not in PAYMENT_METHODS:
        return jsonify({"error": "Invalid payment method selected."}), 400
    if not isinstance(raw_items, list) or not raw_items:
        return jsonify({"error": "Your cart is empty. Add at least one dish."}), 400

    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        return jsonify({"error": "Selected restaurant could not be found."}), 404
    if not restaurant.get("is_open", True):
        return jsonify({"error": f"{restaurant['name']} is currently closed for orders."}), 400

    # Authoritative server-side price lookup from DynamoDB / local store
    menu_lookup = {m["item_id"]: m for m in store.list_menu(restaurant_id=restaurant_id)}
    line_items: List[Dict[str, Any]] = []
    subtotal = Decimal("0.00")

    for req_item in raw_items:
        if not isinstance(req_item, dict):
            return jsonify({"error": "Invalid cart item entry."}), 400
        item_id = safe_str(req_item.get("item_id"), 60)
        try:
            qty = int(req_item.get("qty", 0))
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid item quantity."}), 400
        if qty < 1 or qty > 25:
            return jsonify({"error": "Item quantity must be between 1 and 25."}), 400

        menu_item = menu_lookup.get(item_id)
        if not menu_item:
            return jsonify({"error": f"Menu item '{item_id}' does not belong to {restaurant['name']}."}), 400
        if not menu_item.get("is_available", True):
            return jsonify({"error": f"Sorry, '{menu_item['name']}' is currently sold out."}), 400

        unit_price = to_decimal(menu_item["price"])
        line_sub = (unit_price * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        subtotal += line_sub
        line_items.append({
            "item_id": item_id,
            "name": menu_item["name"],
            "qty": qty,
            "unit_price": float(unit_price),
            "subtotal": float(line_sub),
            "is_veg": bool(menu_item.get("is_veg", True)),
        })

    min_order = to_decimal(restaurant.get("min_order", 0), Decimal("0"))
    if subtotal < min_order:
        return jsonify({"error": f"Minimum order for {restaurant['name']} is ₹{min_order:.0f}."}), 400

    delivery_fee = to_decimal(restaurant.get("delivery_fee", 0), Decimal("0"))
    discount = Decimal("0.00")
    if promo_code:
        discount, _, promo_err = calculate_promo_discount(promo_code, subtotal, delivery_fee)
        if promo_err:
            return jsonify({"error": promo_err}), 400

    try:
        tip = to_decimal(payload.get("tip", 0), Decimal("0"))
        if tip < 0 or tip > 1000:
            return jsonify({"error": "Tip must be between ₹0 and ₹1,000."}), 400
    except ValueError:
        return jsonify({"error": "Invalid tip amount."}), 400

    tax = (subtotal * TAX_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total = max(Decimal("0.00"), subtotal + delivery_fee + tax - discount + tip).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    now = utc_now_iso()
    order_id = store.next_order_id()
    order = {
        "order_id": order_id,
        "customer_name": customer_name,
        "customer_email": customer_email,
        "customer_phone": customer_phone,
        "delivery_address": delivery_address,
        "delivery_notes": delivery_notes,
        "restaurant_id": restaurant_id,
        "restaurant_name": restaurant["name"],
        "items": line_items,
        "subtotal": float(subtotal),
        "delivery_fee": float(delivery_fee),
        "tax": float(tax),
        "discount": float(discount),
        "tip": float(tip),
        "promo_code": promo_code,
        "total": float(total),
        "payment_method": payment_method,
        "status": "PLACED",
        "estimated_delivery_mins": int(restaurant.get("delivery_time_mins", 28)),
        "status_history": [
            {"status": "PLACED", "timestamp": now, "note": f"Order placed via {payment_method} and sent to kitchen."}
        ],
        "created_at": now,
        "updated_at": now,
    }

    store.save_order(order)

    notif = store.publish_notification(
        event_type="ORDER_PLACED",
        subject=f"CloudBite Order #{order_id} Placed",
        message=(
            f"Hi {customer_name}, your order #{order_id} from {restaurant['name']} "
            f"for ₹{total:.2f} ({payment_method}) has been received! "
            f"Estimated delivery: {order['estimated_delivery_mins']} mins."
        ),
        order_id=order_id,
        restaurant_id=restaurant_id,
        metadata={"total": float(total), "items_count": sum(i["qty"] for i in line_items)},
    )

    return jsonify({
        "message": f"Order #{order_id} placed successfully!",
        "order": order,
        "notification": notif,
    }), 201


@app.route("/api/orders/<order_id>/status", methods=["PATCH", "POST"])
def api_update_order_status(order_id: str):
    order = store.get_order(order_id)
    if not order:
        return jsonify({"error": "Order not found."}), 404

    payload = request.get_json(silent=True) or {}
    new_status = safe_str(payload.get("status"), 30).upper()
    note = safe_str(payload.get("note"), 200)

    if new_status not in ORDER_STATUSES:
        return jsonify({"error": f"Invalid status '{new_status}'."}), 400

    current_status = order.get("status", "PLACED")
    if new_status == current_status:
        return jsonify({"message": f"Order is already {new_status}.", "order": order})

    allowed = VALID_TRANSITIONS.get(current_status, [])
    if new_status not in allowed:
        return jsonify({
            "error": f"Cannot transition order from {current_status} to {new_status}. Allowed: {', '.join(allowed) or 'none'}."
        }), 409

    default_notes = {
        "CONFIRMED": f"Accepted by {order['restaurant_name']} kitchen.",
        "PREPARING": "Chefs are preparing your dishes fresh.",
        "OUT_FOR_DELIVERY": "Delivery partner picked up your order and is heading your way.",
        "DELIVERED": "Order delivered successfully. Bon appétit!",
        "CANCELLED": "Order was cancelled before preparation began.",
    }
    now = utc_now_iso()
    order["status"] = new_status
    order["updated_at"] = now
    order.setdefault("status_history", []).append({
        "status": new_status,
        "timestamp": now,
        "note": note or default_notes.get(new_status, f"Status changed to {new_status}."),
    })
    store.save_order(order)

    notif = store.publish_notification(
        event_type=f"ORDER_{new_status}",
        subject=f"CloudBite Order #{order_id} — {new_status.replace('_', ' ').title()}",
        message=f"Order #{order_id} ({order['restaurant_name']}): {order['status_history'][-1]['note']}",
        order_id=order_id,
        restaurant_id=order.get("restaurant_id", ""),
        metadata={"previous_status": current_status, "new_status": new_status},
    )

    return jsonify({
        "message": f"Order #{order_id} updated to {new_status.replace('_', ' ')}.",
        "order": order,
        "notification": notif,
    })


@app.route("/api/orders/<order_id>/cancel", methods=["POST"])
def api_cancel_order(order_id: str):
    order = store.get_order(order_id)
    if not order:
        return jsonify({"error": "Order not found."}), 404
    if order.get("status") not in CANCELLABLE_STATUSES:
        return jsonify({"error": "Orders can only be cancelled while PLACED or CONFIRMED."}), 409

    payload = request.get_json(silent=True) or {}
    reason = safe_str(payload.get("reason"), 200) or "Cancelled by customer."
    now = utc_now_iso()
    order["status"] = "CANCELLED"
    order["updated_at"] = now
    order.setdefault("status_history", []).append({
        "status": "CANCELLED",
        "timestamp": now,
        "note": reason,
    })
    store.save_order(order)

    notif = store.publish_notification(
        event_type="ORDER_CANCELLED",
        subject=f"CloudBite Order #{order_id} Cancelled",
        message=f"Order #{order_id} from {order['restaurant_name']} has been cancelled. Reason: {reason}",
        order_id=order_id,
        restaurant_id=order.get("restaurant_id", ""),
    )
    return jsonify({
        "message": f"Order #{order_id} cancelled.",
        "order": order,
        "notification": notif,
    })


@app.route("/api/orders/<order_id>", methods=["DELETE"])
def api_delete_order(order_id: str):
    deleted = store.delete_order(order_id)
    if not deleted:
        return jsonify({"error": "Order not found."}), 404
    return jsonify({"message": f"Order #{order_id} deleted."})


# ---------------------------------------------------------------------------
# REST API: SNS Notifications Feed & Test Publisher
# ---------------------------------------------------------------------------
@app.route("/api/notifications", methods=["GET"])
def api_list_notifications():
    order_id = (request.args.get("order_id") or "").strip() or None
    try:
        limit = max(1, min(int(request.args.get("limit", 40)), 150))
    except ValueError:
        limit = 40
    items = store.list_notifications(order_id=order_id, limit=limit)
    return jsonify({
        "notifications": items,
        "total": len(items),
        "sns_enabled": store.sns_enabled,
        "mode": store.mode,
    })


@app.route("/api/notifications/test", methods=["POST"])
def api_test_notification():
    payload = request.get_json(silent=True) or {}
    subject = safe_str(payload.get("subject"), 95) or "CloudBite SNS Diagnostic Alert"
    message = safe_str(payload.get("message"), 400) or (
        f"Test notification triggered from CloudBite Admin Console ({store.mode} mode, region {AWS_REGION})."
    )
    notif = store.publish_notification(
        event_type="SYSTEM_ALERT",
        subject=subject,
        message=message,
        metadata={"source": "admin_console", "mode": store.mode},
    )
    return jsonify({
        "message": "Notification published via Amazon SNS." if notif["channel"] == "AWS_SNS" else "Notification simulated in Local Demo Mode.",
        "notification": notif,
    })


# ---------------------------------------------------------------------------
# Local Entrypoint (Compatible with EC2 + Gunicorn)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    host = os.getenv("FLASK_HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "false").strip().lower() in {"1", "true", "yes"}
    logger.info("Launching CloudBite on http://%s:%s [mode=%s]", host, port, store.mode)
    app.run(host=host, port=port, debug=debug)
