"""Decode the public OLX React server-rendered page state without executing JS."""
import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from .client import ORIGIN, Failure, eligible, upstream, usage
from .schema import drift, validate

CATEGORIES = {
    ("sale", "apartment"): "apartamente-garsoniere-de-vanzare",
    ("rent", "apartment"): "apartamente-garsoniere-de-inchiriat",
    ("sale", "house"): "case-de-vanzare",
    ("rent", "house"): "case-de-inchiriat",
    ("sale", "land"): "terenuri",
}
SORTS = {"price-asc": "filter_float_price:asc", "price-desc": "filter_float_price:desc", "newest": "created_at:desc"}  # OLX search[order]
STATE = re.compile(r'\b__PRERENDERED_STATE__\s*=\s*("(?:[^"\\]++|\\.)*+")')
VERSION = re.compile(r'<meta\s+name="version"\s+content="([^"]+)"')


def decode(page, kind, client):
    matched = STATE.search(page.body)
    try:
        state = json.loads(json.loads(matched[1])) if matched else None
    except (ValueError, RecursionError):
        state = None
    if not isinstance(state, dict):
        raise drift(client.command, "state", "has no readable prerendered state")
    validate(state, kind, client.command, client.warnings)
    build = VERSION.search(page.body)
    return state, build[1] if build else None


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def label(value):
    if not isinstance(value, str):
        return ""
    plain = unicodedata.normalize("NFKD", value.casefold()).encode("ascii", "ignore").decode()
    return re.sub("[^a-z0-9]+", "-", plain).strip("-")


def slug(value):
    if not value:
        return ""
    if re.fullmatch(r"[a-zA-Z0-9-]+_\d+", value):
        return value.lower()
    result = label(value)
    if not result:
        raise usage("A location name needs at least one letter or digit.")
    return result


def number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (float, int)):
        return value if math.isfinite(value) else None
    if isinstance(value, str) and re.fullmatch(r"-?\d+(?:[.,]\d+)?", value.strip()):
        return float(value.replace(",", ".")) if "." in value or "," in value else int(value)
    return None


def param(params, *keys):
    return next((p for p in params if p.get("key") in keys), {})


def attr_number(params, *keys):
    item = param(params, *keys)
    result = number(item.get("normalizedValue"))
    if result is not None:
        return result
    value = item.get("value", "")
    match = re.fullmatch(r"(-?\d+(?:[.,]\d+)?)\s*(?:m²|m2)?", str(value))
    return number(match[1]) if match else None


def displayed_price(value):
    if not isinstance(value, str):
        return None, None
    match = re.fullmatch(r"(\d+(?:[ .\u00a0\u202f]\d{3})*(?:,\d{1,2})?)\s*(€|EUR|lei|RON)",
                         value.strip(), re.I)
    if match is None:
        return None, None
    currency = "EUR" if match[2].upper() in ("€", "EUR") else "RON"
    return number(re.sub(r"[ .\u00a0\u202f]", "", match[1])), currency


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).isoformat() if parsed.utcoffset() is not None else None


def normalize(ad, categories, page, detailed=False):
    location = object_or_empty(ad.get("location"))
    coords = object_or_empty(ad.get("map"))
    cat_id = object_or_empty(ad.get("category")).get("id")
    category = object_or_empty(categories.get(str(cat_id)))
    category_path = category.get("path") or ""
    params = [p for p in ad.get("params") or [] if isinstance(p, dict)]
    price_data = object_or_empty(ad.get("price"))
    regular = object_or_empty(price_data.get("regularPrice"))
    regular_value = number(regular.get("value"))
    regular_currency = regular.get("currencyCode")
    price, currency = displayed_price(price_data.get("displayValue"))
    price_source = "display" if price is not None else None
    if price is None:
        price, currency = regular_value, regular_currency
        price_source = "regular" if price is not None else None
    usable = attr_number(params, "m", "usable_area")
    price_m2 = attr_number(params, "price_per_m2", "price_per_sqm")
    price_basis = "site" if price_m2 is not None else None
    if price_m2 is None and price is not None and usable and usable > 0:
        price_m2 = round(price / usable, 2)
        price_basis = "price / usable_m2"
    rooms = attr_number(params, "rooms", "bedrooms", "camere")
    rooms_min = rooms
    suffix = re.search(r"/([1-4])-camer[ae]$", category_path)
    if rooms is None and suffix:
        rooms_min = int(suffix[1])
        rooms = rooms_min if rooms_min < 4 else None
    floor_param = param(params, "floor")
    floor = number(floor_param.get("value"))
    if floor is None and label(str(floor_param.get("value", ""))) == "parter":
        floor = 0
    business = ad.get("isBusiness")
    previous = ad.get("previousPrice", price_data.get("previousPrice", regular.get("previousPrice")))
    previous_value = number(previous.get("value")) if isinstance(previous, dict) else number(previous)
    previous_currency = previous.get("currencyCode") if isinstance(previous, dict) else None
    construction = param(params, "constructie", "year_built")
    return {
        "id": ad["id"], "url": ad["url"], "title": ad.get("title"),
        "description": ad.get("description"), "status": ad.get("status"),
        "source_url": page.source_url, "retrieved_utc": page.retrieved_utc,
        "detail_status": "found" if detailed else None,
        "category_id": cat_id, "category_path": category_path or None,
        "price": price, "currency": currency, "price_label": price_data.get("displayValue"),
        "price_source": price_source, "site_regular_price": regular_value,
        "site_regular_currency": regular_currency,
        "negotiable": regular.get("negotiable"), "price_per_m2": price_m2,
        "price_per_m2_basis": price_basis, "usable_m2": usable,
        "built_m2": attr_number(params, "suprafata_construita", "built_area"),
        "rooms": rooms, "rooms_min": rooms_min,
        "floor": floor, "floor_label": floor_param.get("value"),
        "floor_key": floor_param.get("normalizedValue"),
        "total_floors": attr_number(params, "total_floors", "etaje"),
        "year_built": attr_number(params, "constructie", "year_built"),
        "year_built_label": construction.get("value"),
        "county": location.get("regionName"), "county_id": location.get("regionId"),
        "city": location.get("cityName"), "city_id": location.get("cityId"),
        "zone": location.get("districtName") or location.get("neighbourhood"),
        "address": location.get("address"), "location_text": location.get("pathName"),
        "lat": number(coords.get("lat")), "lon": number(coords.get("lon")),
        "map_exact": coords.get("show_detailed"), "map_radius": coords.get("radius"),
        "seller_type": "agency" if business is True else "private" if business is False else None,
        "seller_site_type": object_or_empty(ad.get("user")).get("sellerType"),
        "created_utc": timestamp(ad.get("createdTime")), "refreshed_utc": timestamp(ad.get("lastRefreshTime")),
        "promoted_utc": timestamp(ad.get("pushupTime")), "valid_to_utc": timestamp(ad.get("validToTime")),
        "modified_utc": timestamp(ad.get("modifiedTime")), "views": ad.get("viewsCount", ad.get("viewCount")),
        "previous_price": previous_value, "previous_currency": previous_currency,
        "site_price_history": ad.get("priceHistory", price_data.get("priceHistory")),
        "photos": [url for url in ad.get("photos") or [] if isinstance(url, str)],
        "attributes": params, "partner": object_or_empty(ad.get("partner")).get("code") or None,
        "external_url": ad.get("externalUrl"),
    }


def detail(client, url):
    if not eligible(url) or not urlsplit(url).path.startswith("/d/oferta/"):
        raise usage("Provide a full www.olx.ro /d/oferta/ listing URL.")
    page = client.get(url)
    if page is None:
        return None, None
    state, build = decode(page, "detail", client)
    ad, categories = state["ad"]["ad"], state["categories"]["list"]
    if object_or_empty(object_or_empty(ad).get("category")).get("type") != "real_estate":
        raise usage("The URL must point to an OLX real estate listing.")
    return normalize(ad, categories, page, detailed=True), build


def seller(client, user, page_n):
    """A seller's public ad page (every category: the page has no category filter): the seller card and one page of ad rows."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", user):
        raise usage("The seller slug is the part after /oferte/user/ in the seller's page URL.")
    page = client.get(f"{ORIGIN}/oferte/user/{user}/" + (f"?page={page_n}" if page_n > 1 else ""))
    if page is None:
        return None
    matched = STATE.search(page.body)
    try:
        state = json.loads(json.loads(matched[1]))
        card, listing, categories = state["userListing"]["seller"]["data"], state["userListing"]["userListing"], state["categories"]["list"]
        rows = [normalize(ad, categories, page) for ad in listing["ads"]]
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise drift(client.command, "state", "has no readable seller listing") from None
    more = page_n < listing["totalPages"]
    return {"seller": {key: card.get(key) for key in ("id", "name", "created", "is_business", "last_seen", "user_ads_url", "type")},
            "items": rows, "total": listing["totalElements"], "page": page_n, "pages": listing["totalPages"],
            "truncated": more, "next_cursor": page_n + 1 if more else None}


@dataclass(frozen=True)
class Search:
    category: str
    county: str
    city: str
    price_min: float | None
    price_max: float | None
    currency: str | None
    rooms: int | None
    surface_min: float | None
    surface_max: float | None
    floor: str | None
    seller: str | None

    @classmethod
    def from_args(cls, args):
        category = CATEGORIES.get((args.deal, args.property))
        if not category:
            raise usage("OLX exposes one land category and no separate land rental route.")
        for lo, hi in ((args.price_min, args.price_max), (args.surface_min, args.surface_max)):
            if lo is not None and hi is not None and lo > hi:
                raise usage("A minimum cannot exceed its maximum.")
        floor = label(args.floor) if args.floor else None
        if args.floor is not None and not floor:
            raise usage("Provide a floor number or an OLX floor label.")
        if floor in ("0", "parter"):
            floor = "0"
        if args.floor and re.fullmatch(r"-\d+", args.floor):
            floor = args.floor
        return cls(category, slug(args.county).removesuffix("-judet"), slug(args.city),
                   args.price_min, args.price_max, args.currency, args.rooms,
                   args.surface_min, args.surface_max, floor, args.seller)

    def url(self, page, sort=None):
        location = self.city or (self.county + "-judet" if self.county else "")
        path = "/".join(filter(None, ("imobiliare", self.category, location)))
        params = {**({"search[order]": SORTS[sort]} if sort else {}), **({"currency": self.currency} if self.currency else {}),
                  **({"page": page} if page > 1 else {})}
        return f"{ORIGIN}/{path}/" + ("?" + urlencode(params) if params else "")

    def matches(self, row):
        """True, False, or None when the ad does not state its rooms, price or surface (and no other filter rules it out)."""
        unknown = self.rooms is not None and row["rooms"] is None and row["rooms_min"] is None
        for field, lo, hi in (
            ("price", self.price_min, self.price_max),
            ("usable_m2", self.surface_min, self.surface_max),
        ):
            value = row[field]
            if value is None:
                unknown = unknown or lo is not None or hi is not None
            elif lo is not None and value < lo or hi is not None and value > hi:
                return False
        if self.rooms is not None and not unknown and (
            row["rooms"] != self.rooms and not (self.rooms == 4 and row["rooms_min"] == 4)
        ):
            return False
        if self.floor is not None and self.floor not in (
            str(row["floor"]), label(str(row["floor_label"])), label(str(row["floor_key"])),
        ):
            return False
        return (None if unknown else True) if self.seller in (None, row["seller_type"]) else False


def since_utc(text):
    """YYYY-MM-DD or Nd -> UTC ISO start, compared as a string with each row's created_utc."""
    if re.fullmatch(r"\d{1,4}d", text):
        return (datetime.now(timezone.utc) - timedelta(days=int(text[:-1]))).isoformat()
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).isoformat()


def county_city(client, query):
    """The slug_ID of query.city inside query.county, read from the county page's own listings."""
    page = client.get(replace(query, city="").url(1))
    ads = decode(page, "search", client)[0]["listing"]["listing"]["ads"] if page else []
    for ad in ads:
        where = object_or_empty(object_or_empty(ad).get("location"))
        if label(where.get("cityName")) == query.city and label(where.get("regionName")) == query.county and where.get("cityId"):
            return where.get("cityNormalizedName") or f"{query.city}_{where['cityId']}"
    raise usage(f"OLX resolves '{query.city}' to another county and the {query.county} page shows no listing there: "
                "pass the town's OLX slug_ID (name_cityid, city_id is in result rows).")


BUDGET, BUDGET_ALL = 20, 200  # CONTRACT rule 16: network requests per run, then stop with next_cursor


def search(client, query, limit, cursor, with_details, progress, sort=None, posted_since=None, budget=BUDGET):
    # sort and posted_since stay out of Search: its fields are the snapshot scope that `diff` matches on
    scope = {**vars(query), **({"sort": sort} if sort else {}), **({"posted_since": posted_since} if posted_since else {})}
    fingerprint = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()[:16]
    posted_since = posted_since and since_utc(posted_since)
    page_n, index = 1, 0
    if cursor:
        match = re.fullmatch(r"([a-f0-9]{16}):([1-9]\d{0,5}):(\d{1,6})", cursor)
        if match is None or match[1] != fingerprint:
            raise usage("The cursor is invalid or belongs to another search.")
        page_n, index = int(match[2]), int(match[3])
    rows, seen, builds = [], set(), set()
    next_cursor = None
    location_identity = None
    capped = False
    unverified = 0
    start = client.requests
    if query.city and query.county and not re.search(r"_\d+$", query.city):  # a slug_ID is already exact
        # An explicit county means the name is shared: resolve it inside the county first (the web picks county, then town). The bare name's page
        # would be another county's, one wasted read. A town missing from the county's first page keeps the bare slug (it may still be unique).
        try:
            query = replace(query, city=county_city(client, query))
        except Failure as error:
            if error.exit_code != 2:
                raise
    while True:
        if client.requests - start >= budget:
            next_cursor = f"{fingerprint}:{page_n}:{index}"
            break
        page = client.get(query.url(page_n, sort))
        if page is None:
            if page_n != 1:
                raise upstream("pagination", "An expected OLX results page disappeared.")
            if query.city or query.county:
                raise usage(f"OLX has no page for {query.city or query.county!r}: check the spelling of the town or county, or use the town's slug_ID.")
            raise upstream("upstream", "OLX no longer has this category page.")
        state, build = decode(page, "search", client)
        if build:
            builds.add(build)
        section, categories = state["listing"], state["categories"]["list"]
        listing = section["listing"]
        if client.snapshot_page_limit is not None and listing["totalPages"] > client.snapshot_page_limit:
            raise upstream("selftest_scope", "The selftest location no longer fits in one page.")
        progress["pages"] += 1
        location = section.get("friendlyLinks") or {}
        select = location.get("data") or {}
        names = (location.get("metadata") or {}).get("names") or {}
        region = (names.get("location") or {}).get("region") or {}
        region_slug = slug(region.get("normalized_name")).removesuffix("-judet")
        if (query.city and not select.get("city_id")) or (query.county and query.county != region_slug):
            raise usage("OLX did not resolve this location. Use the city slug or slug_ID from OLX.")
        identity = (select.get("region_id"), select.get("city_id"))
        category = categories.get(str(listing.get("categoryId"))) or {}
        category_path = "imobiliare/" + query.category
        if category.get("path") != category_path or (
            location_identity is not None and identity != location_identity
        ) or listing["pageNumber"] != page_n - 1:
            raise upstream("pagination", "OLX returned a different category, location or page.")
        if query.city and not query.county and location_identity is None and not re.search(r"_\d+$", query.city):
            read = f"OLX read {query.city} in {region_slug} county"
            if not listing["visibleElements"]:  # maybe a namesake: an empty answer would be about the wrong town
                raise usage(f"{read}, where there are no such ads. Pass --county: another county may have a town of that name.")
            client.warnings.append(f"{read}. If you meant a town of the same name elsewhere, add --county.")
        location_identity = identity
        progress["site_visible_count"] = listing["visibleElements"]
        progress["site_page_count"] = listing["totalPages"]
        capped |= listing["visibleElements"] > listing["totalElements"]
        ads = listing["ads"]
        # Seed IDs skipped by a cursor on this page so repeated promoted cards stay deduplicated.
        seen.update(a.get("id") for a in ads[:index] if isinstance(a, dict))
        for offset, ad in enumerate(ads[index:], start=index):
            row = normalize(ad, categories, page)
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            if query.currency and row["currency"] not in (None, query.currency):  # dropping it would hide a real ad
                raise drift(client.command, f"ad {row['id']} price", f"is not in {query.currency}, the currency asked for")
            path = row["category_path"] or ""
            if (path != category_path and not path.startswith(category_path + "/")) or (
                identity[0] and row["county_id"] != identity[0]
            ) or (identity[1] and row["city_id"] != identity[1]) or (
                posted_since and (row["created_utc"] or "") < posted_since
            ):
                continue
            match = query.matches(row)
            unverified += match is None
            if not match:
                continue
            if with_details:
                if not eligible(row["url"]) or not urlsplit(row["url"]).path.startswith("/d/oferta/"):
                    row["detail_status"] = "external_or_invalid_url"
                elif client.requests - start >= budget:
                    next_cursor = f"{fingerprint}:{page_n}:{offset}"
                    break
                else:
                    item, build = detail(client, row["url"])
                    if build:
                        builds.add(build)
                    if item is None:
                        row["detail_status"] = "not_found"
                    elif item["id"] != row["id"]:
                        raise upstream("listing_mismatch", "A detail page returned a different OLX listing ID.")
                    else:
                        if row["price"] is not None and item["currency"] != row["currency"]:  # the detail page shows the ad's own currency; the filters read the list's
                            item.update({key: row[key] for key in ("price", "currency", "price_label", "price_source", "price_per_m2", "price_per_m2_basis")})
                        row = item
                        progress["details"] += 1
            rows.append(row)
            progress["results"] = len(rows)
            if limit is not None and len(rows) >= limit:
                if offset + 1 < len(ads):
                    next_cursor = f"{fingerprint}:{page_n}:{offset + 1}"
                elif page_n < listing["totalPages"]:
                    next_cursor = f"{fingerprint}:{page_n + 1}:0"
                break
        if next_cursor or page_n >= listing["totalPages"]:
            break
        page_n += 1
        index = 0
    return {
        "items": rows, "unverified": unverified, "next_cursor": next_cursor, "max_requests": budget, "site_capped": capped,
        "web_builds": sorted(builds), "query": scope,
    }
