"""Collect Instagram profile counts from public HTML, a signed-in browser, or saved pages."""

import argparse
import csv
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

SCRAPER_DIR = Path(__file__).resolve().parent
RESULT_CSV = SCRAPER_DIR.parents[1] / "data" / "ig_brand_info.csv"
PROFILE_STATE_CSV = SCRAPER_DIR / "ig_brand_info.state.csv"
BROWSER_STATE = SCRAPER_DIR / ".ig_browser_state.json"
HANDLE = re.compile(r"[a-z0-9_.]{1,30}", re.ASCII)
NUMBER = r"(?:[0-9]{1,3}(?:[, ][0-9]{3})+|[0-9]+)(?:\.[0-9]+)?\s*[kKmMbB萬万億亿]?"
MULTIPLIER = dict(k=1000, m=1000000, b=1000000000, 萬=10000, 万=10000, 億=100000000, 亿=100000000)
LABELS = {
    "followers": r"followers?|位粉[絲丝]|粉[絲丝]",
    "followees": r"following|追[蹤踪]中|人追[蹤踪]中|关注",
    "posts": r"posts?|篇[貼贴]文|[貼贴]文|帖子",
}
COUNT_KEYS = {
    "followers": ("follower_count", "followers_count", "edge_followed_by"),
    "followees": ("following_count", "follows_count", "edge_follow"),
    "posts": ("all_media_count", "media_count", "edge_owner_to_timeline_media"),
}
CATEGORY_KEYS = ("business_category_name", "category_name", "category_label", "category")
BIO_KEYS = ("biography", "biography_text")
STRUCTURED_PROFILE_FIELDS = {
    "profile_name": ("full_name", "display_name"),
    "profile_text": BIO_KEYS,
    "category": CATEGORY_KEYS,
}
PROFILE_KEYS = set().union(*STRUCTURED_PROFILE_FIELDS.values(), *COUNT_KEYS.values())
PROFILE_FIELDS = tuple(STRUCTURED_PROFILE_FIELDS)
RESULT_FIELDS = ("brand_id", *LABELS, *PROFILE_FIELDS, "profile_checked_at")
ENRICH_FIELDS = (*PROFILE_FIELDS, *LABELS)
FIELD_ALIASES = {
    "profile_name": ("full_name", "fullName", "display_name"),
    "profile_text": ("biography", "biography_text"),
    "category": ("brand_category", "business_category", "businessCategoryName", "category_name"),
}
FIELDS = (
    *RESULT_FIELDS,
    *(f"{metric}_{suffix}" for metric in LABELS for suffix in ("raw", "is_exact", "source")),
    *(f"{field}_source" for field in PROFILE_FIELDS),
    "scraped_at", "status", "detail", "apify_status",
    "profile_check_source", "profile_check_status", "profile_check_detail", "profile_check_fields",
)
APIFY_COUNTS = {"followers": "followersCount", "followees": "followsCount", "posts": "postsCount"}
APIFY_PROFILE_FIELDS = {"profile_name": "fullName", "profile_text": "biography", "category": "businessCategoryName"}
APIFY_ARCHIVES = (SCRAPER_DIR / "ig_apify.csv", SCRAPER_DIR / "ig_apify_next.csv")
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}
INSTAGRAM = "https://www.instagram.com"
STOP_STATUSES = {"login_required", "restricted", "rate_limited", "request_error"}


def normalize_handle(value):
    return (value or "").strip().lstrip("@").lower()


def normalized_text(value):
    return unicodedata.normalize("NFKC", value)


def optional_text(value):
    text = value.strip() if isinstance(value, str) else ""
    return "" if text.lower() == "null" else text


def parse_count(raw):
    value = normalized_text(raw).strip().lower()
    if not re.fullmatch(NUMBER, value):
        return None, None
    unit = value[-1] if value[-1] in MULTIPLIER else ""
    number = (value[:-1] if unit else value).replace(",", "").replace(" ", "")
    if "." in number and not unit:
        return None, None
    return round(Decimal(number) * MULTIPLIER.get(unit, 1)), not unit


def profile_handle(url):
    parsed = urlsplit(url)
    if parsed.hostname not in INSTAGRAM_HOSTS:
        return None
    handle = normalize_handle(parsed.path.strip("/"))
    return handle if HANDLE.fullmatch(handle) else None


class ProfileHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.canonical = ""
        self.scripts = []
        self.json_script = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("content"):
            key = attrs.get("property") or attrs.get("name")
            self.meta.setdefault(key, attrs["content"])
        elif tag == "link" and attrs.get("rel") == "canonical":
            self.canonical = attrs.get("href") or ""
        elif tag == "script":
            self.json_script = attrs.get("type") in {"application/json", "application/ld+json"}

    def handle_endtag(self, tag):
        if tag == "script":
            self.json_script = False

    def handle_data(self, data):
        if self.json_script and any(key in data for key in ('"username"', '"ProfilePage"', '"Person"', '"Organization"')):
            self.scripts.append(data)


def profile_objects(scripts, brand):
    for script in scripts:
        try:
            pending = [json.loads(script)]
        except (ValueError, RecursionError):
            continue
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                username = value.get("username")
                if isinstance(username, str) and username.lower() == brand and PROFILE_KEYS.intersection(value):
                    yield value
                if value.get("@type") in ("Person", "Organization") and isinstance(value.get("url"), str):
                    if profile_handle(value["url"]) == brand:
                        profile = {"full_name": value.get("name"), "biography": value.get("description")}
                        if any(optional_text(text) for text in profile.values()):
                            yield profile
                pending.extend(reversed(value.values()))
            elif isinstance(value, list):
                pending.extend(reversed(value))


def structured_count(profile, metric):
    for key in COUNT_KEYS[metric]:
        count = profile.get(key)
        if isinstance(count, dict):
            count = count.get("count")
        if type(count) is int and count >= 0:
            return count
    return None


def structured_profile_fields(profiles, source):
    fields = {}
    for field, keys in STRUCTURED_PROFILE_FIELDS.items():
        value = next(
            (value for profile in profiles for key in keys if (value := optional_text(profile.get(key)))),
            "",
        )
        if value:
            fields[field] = value
            fields[f"{field}_source"] = source
    return fields


def has_counts(row):
    return all(row.get(key) not in (None, "") for key in LABELS)


def count_from_text(text, metric):
    match = re.search(
        rf"(?<![\w.,])({NUMBER})\s*(?:{LABELS[metric]})(?![a-z])",
        normalized_text(text), re.I,
    )
    return match[1].strip() if match else ""


def extract_profile(document, brand, source):
    page = ProfileHTML()
    page.feed(document)
    page.close()
    profiles = list(profile_objects(page.scripts, brand))
    og_url = page.meta.get("og:url") or page.canonical
    description = page.meta.get("og:description") or page.meta.get("description") or ""
    description_handle = re.search(r"\(@([a-z0-9_.]+)\)\s*$", description, re.I | re.ASCII)
    title = re.fullmatch(
        r"(?P<name>.+?)\s+\(@(?P<handle>[a-z0-9_.]+)\)\s*[•·]\s*Instagram photos and videos",
        page.meta.get("og:title", ""), re.IGNORECASE,
    )
    bio_description = re.fullmatch(
        r'(?P<summary>.*?)\s-\s.*?\(@(?P<handle>[a-z0-9_.]+)\) on Instagram:\s*"(?P<bio>.*)"\s*',
        page.meta.get("description") or "", re.IGNORECASE | re.DOTALL,
    )
    if bio_description and not all(count_from_text(bio_description["summary"], metric) for metric in LABELS):
        bio_description = None
    identity = profile_handle(og_url)
    if not identity and description_handle:
        identity = description_handle[1].lower()
    if not identity and bio_description:
        identity = bio_description["handle"].lower()
    if not identity and title:
        identity = title["handle"].lower()
    if identity and identity != brand:
        return {"status": "profile_mismatch", "detail": f"HTML identifies @{identity}"}
    if not identity and not profiles:
        return {"status": "profile_unreadable", "detail": "No matching profile metadata"}

    # The counts precede the display name or biography in the profile description.
    summary = description.split(" - ", 1)[0]
    result = {}
    for metric in LABELS:
        count = next(
            (count for profile in profiles if (count := structured_count(profile, metric)) is not None),
            None,
        )
        if count is not None:
            raw, exact, method = str(count), True, "json"
        else:
            raw = count_from_text(summary, metric)
            count, exact = parse_count(raw)
            method = "meta"
        if count is not None:
            result.update({
                metric: count,
                f"{metric}_raw": raw,
                f"{metric}_is_exact": exact,
                f"{metric}_source": f"{source}_{method}",
            })

    result.update(structured_profile_fields(profiles, f"{source}_json"))
    if "profile_name" not in result and title and title["handle"].lower() == brand:
        if name := optional_text(title["name"]):
            result.update(profile_name=name, profile_name_source=f"{source}_meta")
    if "profile_text" not in result and bio_description and bio_description["handle"].lower() == brand:
        # Instagram's profile-specific meta description quotes the bio after the handle.
        if bio := optional_text(bio_description["bio"]):
            result.update(profile_text=bio, profile_text_source=f"{source}_meta")

    if not result:
        return {"status": "profile_unreadable", "detail": "Matching profile has no supported fields"}
    return result


class InstagramRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destination = urlsplit(newurl)
        if destination.scheme != "https" or destination.hostname not in INSTAGRAM_HOSTS:
            raise HTTPError(req.full_url, 403, "Unexpected profile redirect", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def navigation_issue(url, brand=None):
    path = urlsplit(url).path
    if path.startswith(("/accounts/login", "/accounts/signup")):
        return {"status": "login_required", "detail": "Redirected to Instagram login or signup"}
    if path.startswith(("/challenge", "/checkpoint", "/accounts/suspended", "/auth_platform/recaptcha")):
        return {"status": "restricted", "detail": "Redirected to an Instagram restriction page"}
    if brand and profile_handle(url) != brand:
        return {"status": "profile_mismatch", "detail": "Redirected away from the requested handle"}
    return None


def http_failure(code, retry_after=None):
    status = {
        401: "login_required", 403: "restricted", 404: "not_found",
        410: "not_found", 429: "rate_limited",
    }.get(code, "request_error")
    detail = f"HTTP {code}"
    if retry_after:
        detail += f" (Retry-After: {retry_after})"
    return {"status": status, "detail": detail}


def fetch_profile(opener, brand):
    request = Request(
        f"{INSTAGRAM}/{brand}/?hl=en",
        headers={"Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"},
    )
    try:
        with opener.open(request, timeout=20) as response:
            if issue := navigation_issue(response.url, brand):
                return issue
            document = response.read().decode(response.headers.get_content_charset() or "utf-8", errors="replace")
    except HTTPError as error:
        issue = http_failure(error.code, error.headers.get("Retry-After") if error.headers else None)
        error.close()
        return issue
    except (URLError, OSError) as error:
        return {"status": "request_error", "detail": str(error)}
    return extract_profile(document, brand, "public_html")


@contextmanager
def instagram_browser(state=None):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as error:
        raise RuntimeError("Install Playwright in this Python environment to use browser mode.") from error
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=state is not None)
            try:
                context = browser.new_context(locale="en-US", storage_state=state)
                yield context
            finally:
                browser.close()
    except Error as error:
        raise RuntimeError(str(error).splitlines()[0]) from error


def wait_for_browser_login(context, timeout=600):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cookies = context.cookies(INSTAGRAM)
        if not context.pages:
            raise ValueError("The sign-in window was closed. Run --login to try again.")
        if any(cookie["name"] == "sessionid" and cookie["value"] for cookie in cookies):
            for page in context.pages:
                url = page.url
                location = urlsplit(url)
                if (
                    location.hostname in INSTAGRAM_HOSTS
                    and not location.path.startswith(("/accounts/two_factor", "/accounts/onetap"))
                    and not navigation_issue(url)
                ):
                    return cookies
        time.sleep(1)
    raise ValueError("Instagram sign-in did not finish within 10 minutes. Complete verification and try again.")


def save_browser_login(destination):
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise ValueError("Run --login on a computer with a graphical desktop, then use --browser-state.")
    with instagram_browser() as context:
        page = context.new_page()
        page.goto(f"{INSTAGRAM}/accounts/login/", wait_until="domcontentloaded", timeout=30000)
        print("Sign in to Instagram in the browser. Waiting up to 10 minutes; no need to press Enter.", flush=True)
        cookies = wait_for_browser_login(context)
        state = context.storage_state()
        state["cookies"] = cookies
        state["origins"] = [
            entry for entry in state["origins"] if urlsplit(entry["origin"]).hostname in INSTAGRAM_HOSTS
        ]
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=destination.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(state, stream)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    print(f"Saved browser session to {destination}")


def fetch_browser_profile(page, brand):
    from playwright.sync_api import Error, TimeoutError

    try:
        response = page.goto(f"{INSTAGRAM}/{brand}/?hl=en", wait_until="domcontentloaded", timeout=30000)
        if issue := navigation_issue(page.url):
            return issue
        if response and response.status >= 400:
            return http_failure(response.status, response.headers.get("retry-after"))
        if issue := navigation_issue(page.url, brand):
            return issue

        header = page.locator("main header").first
        try:
            header.wait_for(state="visible", timeout=7000)
        except TimeoutError:
            pass  # Some profiles only expose counts in page metadata.

        if issue := navigation_issue(page.url, brand):
            return issue
        if page.locator("input[type=password]").count():
            return {"status": "login_required", "detail": "Instagram displayed a sign-in form"}

        result = extract_profile(page.content(), brand, "browser")
        if result.get("status") == "profile_mismatch":
            return result

        # The account's own follower/following links identify its profile stats.
        followers = header.locator(f'a[href="/{brand}/followers/"]').first
        followees = header.locator(f'a[href="/{brand}/following/"]').first
        if followers.count() and followees.count():
            stats = followers.locator("xpath=ancestor::ul[1]")
            if stats.count():
                text = stats.inner_text(timeout=2000)
                for metric in LABELS:
                    if metric not in result:
                        raw = count_from_text(text, metric)
                        count, exact = parse_count(raw)
                        if count is not None:
                            result.update({
                                metric: count, f"{metric}_raw": raw, f"{metric}_is_exact": exact,
                                f"{metric}_source": "browser_header",
                            })
                if any(metric in result for metric in LABELS):
                    result.pop("status", None)
                    result.pop("detail", None)
        return result
    except Error as error:
        return {"status": "request_error", "detail": str(error).splitlines()[0]}


def read_rows(path, required):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = tuple(reader.fieldnames or ())
        if not set(required).issubset(fields):
            raise ValueError(f"{path} must contain {', '.join(required)}")
        return fields, list(reader)


def normalize_results(fields, existing):
    aliases = {alias for options in FIELD_ALIASES.values() for alias in options}
    columns = tuple(dict.fromkeys((*FIELDS, *(name for name in fields if name not in aliases))))
    results = {}
    for original in existing:
        brand = normalize_handle(original["brand_id"])
        if not HANDLE.fullmatch(brand) or brand in {".", ".."} or None in original:
            raise ValueError(f"Invalid result CSV row for {original['brand_id']!r}")
        row = {key: value for key, value in original.items() if key not in aliases}
        row["brand_id"] = brand
        for field, options in FIELD_ALIASES.items():
            values = {value for key in (field, *options) if (value := optional_text(original.get(key)))}
            if len(values) > 1:
                raise ValueError(f"Conflicting {field} values for @{brand}")
            row[field] = next(iter(values), "")
            if row[field] and not row.get(f"{field}_source"):
                row[f"{field}_source"] = "previous_csv"
        for metric in LABELS:
            if raw := optional_text(row.get(metric)):
                count, exact = parse_count(raw)
                if count is None:
                    raise ValueError(f"Invalid {metric} count for @{brand}: {raw!r}")
                row[metric] = str(count)
                if not row.get(f"{metric}_raw"):
                    row[f"{metric}_raw"] = raw
                if not row.get(f"{metric}_is_exact"):
                    _, raw_exact = parse_count(row[f"{metric}_raw"])
                    row[f"{metric}_is_exact"] = str(exact if raw_exact is None else raw_exact)
            elif metric in row:
                row[metric] = ""
        previous = results.setdefault(brand, {})
        for field, value in row.items():
            if value not in (None, ""):
                if previous.get(field) not in (None, "", value):
                    raise ValueError(f"Conflicting duplicate {field} values for @{brand}")
                previous[field] = value
    return columns, results


def read_categories(path):
    fields, rows = read_rows(path, ())
    if "brand_id" in fields and ("category" in fields or "brand_category" in fields):
        handle_field, source = "brand_id", "provided_csv"
        category_field = "category" if "category" in fields else "brand_category"
    elif {"username", "businessCategoryName"}.issubset(fields):
        handle_field, category_field, source = "username", "businessCategoryName", "apify_csv"
    else:
        raise ValueError(f"{path} must contain brand_id and category or username and businessCategoryName")
    categories = {}
    for row in rows:
        brand = normalize_handle(row[handle_field])
        category = optional_text(row[category_field])
        if brand and category:
            if brand in categories and categories[brand] != category:
                raise ValueError(f"{path} contains conflicting categories for @{brand}")
            categories[brand] = category
    return categories, source


def write_csv(path, fields, rows):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8-sig", newline="", dir=path.parent, delete=False,
    ) as stream:
        temporary = Path(stream.name)
        try:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def save_results(path, fields, results):
    if path.resolve() == RESULT_CSV.resolve():
        metadata = tuple(field for field in fields if field not in RESULT_FIELDS)
        # Save check metadata first. Its timestamp must match the published row on reload.
        write_csv(PROFILE_STATE_CSV, ("brand_id", "profile_checked_at", *metadata), results.values())
        fields = RESULT_FIELDS
    write_csv(path, fields, results.values())


def load_results(path):
    if not path.exists() or not path.stat().st_size:
        return (), FIELDS, {}
    csv_fields, rows = read_rows(path, ("brand_id",))
    fields = csv_fields
    if path.resolve() == RESULT_CSV.resolve() and csv_fields == RESULT_FIELDS and PROFILE_STATE_CSV.is_file():
        state_fields, states = read_rows(PROFILE_STATE_CSV, ("brand_id", "profile_checked_at"))
        metadata = tuple(field for field in state_fields if field not in RESULT_FIELDS)
        fields = (*csv_fields, *metadata)
        by_brand = {state["brand_id"]: state for state in states}
        for row in rows:
            state = by_brand.get(row["brand_id"])
            if state and state["profile_checked_at"] == row["profile_checked_at"]:
                row.update({field: state[field] for field in metadata})
    normalized_fields, results = normalize_results(fields, rows)
    return csv_fields, normalized_fields, results


def merge_result(previous, acquired):
    # Keep a previously acquired value when this source has it missing.
    result = {**previous, **acquired}
    if "status" not in acquired and (
        any(metric in acquired for metric in LABELS)
        or previous.get("status") in (None, "", "success", "partial")
    ):
        result["status"] = "success" if has_counts(result) and result.get("category") else "partial"
        result["detail"] = ""
    return result


def export_apify_input(args, brands, results):
    pending = []
    for brand in brands:
        row = results.get(brand, {})
        if args.refresh:
            pending.append(brand)
            continue
        if row.get("apify_status") == "not_found":
            continue
        if not has_counts(row) or (
            args.include_missing_category and not row.get("category") and row.get("apify_status") != "success"
        ):
            pending.append(brand)
    json.dump({"usernames": pending[:args.limit], "includeAboutSection": False}, sys.stdout, indent=2)
    print()
    return 0


def merge_apify_archive(path, brands, results):
    headers, incoming = read_rows(path, ("username",))
    if not set(headers).intersection((*APIFY_COUNTS.values(), *APIFY_PROFILE_FIELDS.values(), "error")):
        raise ValueError(f"{path} must contain Apify profile fields or an error column")
    allowed = set(brands)
    changed = set()
    not_found = set()
    unmatched = 0
    for record in incoming:
        brand = normalize_handle(record["username"])
        if brand not in allowed:
            unmatched += 1
            continue
        previous = results.get(brand, {"brand_id": brand})
        acquired = {}
        error = (record.get("error") or "").strip().lower()
        if error == "not_found":
            not_found.add(brand)
            if previous.get("apify_status") not in {"success", "not_found"}:
                results[brand] = {**previous, "apify_status": "not_found"}
                changed.add(brand)
            continue
        if error:
            continue
        has_provider_data = False
        for metric, column in APIFY_COUNTS.items():
            raw = (record.get(column) or "").strip()
            count, exact = parse_count(raw)
            if count is not None:
                has_provider_data = True
                if previous.get(metric) in (None, ""):
                    acquired.update({
                        metric: count, f"{metric}_raw": raw, f"{metric}_is_exact": exact,
                        f"{metric}_source": "apify_csv",
                    })
        for field, column in APIFY_PROFILE_FIELDS.items():
            if value := optional_text(record.get(column)):
                has_provider_data = True
                if not previous.get(field):
                    acquired.update({field: value, f"{field}_source": "apify_csv"})
        if has_provider_data and (acquired or previous.get("apify_status") != "success"):
            results[brand] = merge_result(previous, acquired)
            results[brand]["apify_status"] = "success"
            changed.add(brand)
    return changed, not_found, unmatched


def import_apify_results(paths, output, fields, brands, results):
    before = {field: sum(bool(row.get(field)) for row in results.values()) for field in PROFILE_FIELDS}
    changed = set()
    not_found = set()
    unmatched = 0
    for path in paths:
        file_changes, file_not_found, file_unmatched = merge_apify_archive(path, brands, results)
        changed.update(file_changes)
        not_found.update(file_not_found)
        unmatched += file_unmatched
    if changed:
        save_results(output, fields, results)
    filled = {field: sum(bool(row.get(field)) for row in results.values()) - before[field] for field in PROFILE_FIELDS}
    with_counts = sum(has_counts(results[brand]) for brand in changed)
    with_category = sum(bool(results[brand].get("category")) for brand in changed)
    print(
        f"Imported files: {len(paths)} | Updated profiles: {len(changed)} | With all counts: {with_counts} | "
        f"With a category: {with_category} | Apify not found: {len(not_found)} | "
        f"Unmatched CSV rows: {unmatched} | Output: {output}"
    )
    print(
        f"Filled profile names: {filled['profile_name']} | "
        f"Profile text: {filled['profile_text']} | Categories: {filled['category']}"
    )
    return 0


def clean_dataset(output, fields, brands, results):
    for brand in brands:
        results.setdefault(brand, {"brand_id": brand})
    for archive in APIFY_ARCHIVES:
        if archive.is_file():
            merge_apify_archive(archive, brands, results)
    save_results(output, fields, results)
    counts = {field: sum(bool(row.get(field)) for row in results.values()) for field in PROFILE_FIELDS}
    print(
        f"Rows: {len(results)} | Profile names: {counts['profile_name']} | Profile text: {counts['profile_text']} | "
        f"Categories: {counts['category']} | Output: {output}"
    )
    return 0


def profile_check_source(args):
    if args.offline:
        return "saved_html"
    return "browser" if args.browser_state else "public_html"


def collect(args, brands):
    old_fields, fields, results = load_results(args.output)
    if args.clean_data:
        return clean_dataset(args.output, fields, brands, results)
    if args.export_apify:
        return export_apify_input(args, brands, results)
    if args.import_apify:
        return import_apify_results(args.import_apify, args.output, fields, brands, results)
    output_fields = RESULT_FIELDS if args.output.resolve() == RESULT_CSV.resolve() else fields
    updated = old_fields != output_fields
    if args.categories:
        categories, source = read_categories(args.categories)
        for brand in brands:
            if brand in categories:
                acquired = {"category": categories[brand], "category_source": source}
                results[brand] = merge_result(results.get(brand, {"brand_id": brand}), acquired)
                updated = True
    if updated:
        save_results(args.output, fields, results)

    pending = []
    missing = 0
    source = profile_check_source(args)
    for brand in brands:
        row = results.get(brand, {})
        if args.enrich_profiles and not args.refresh:
            missing_fields = {field for field in ENRICH_FIELDS if row.get(field) in (None, "")}
            if not missing_fields:
                continue
            checked_fields = (row.get("profile_check_fields") or "profile_text,category").split(",")
            if (
                not args.offline and row.get("profile_check_source") == source
                and row.get("profile_check_status") in {"complete", "partial", "not_visible", "not_found"}
                and missing_fields.issubset(checked_fields)
            ):
                continue
        if args.offline:
            if not (args.refresh or args.enrich_profiles) and has_counts(row) and row.get("category"):
                continue
            if not (args.html_dir / f"{brand}.html").is_file():
                missing += 1
                continue
        elif not (args.refresh or args.enrich_profiles) and (has_counts(row) or row.get("status") == "not_found"):
            continue
        pending.append(brand)

    if not (args.offline or args.refresh or args.brand):
        if args.enrich_profiles:
            # Defer earlier unreadable pages so restarting can reach other accounts.
            pending.sort(key=lambda brand: (
                results.get(brand, {}).get("profile_check_source") == source
                and results[brand].get("profile_check_status") == "profile_unreadable"
            ))
        else:
            pending.sort(key=results.__contains__)
    pending = pending[:args.limit]
    print(f"Brand IDs: {len(brands)} | This run: {len(pending)} | Missing saved HTML: {missing}", flush=True)
    if args.browser_state and pending:
        with instagram_browser(args.browser_state) as context:
            if not any(cookie["name"] == "sessionid" for cookie in context.cookies(INSTAGRAM)):
                raise ValueError("The browser state has no active Instagram session. Run --login again.")
            page = context.new_page()
            return collect_batch(args, fields, results, pending, lambda brand: fetch_browser_profile(page, brand))
    opener = build_opener(InstagramRedirects())
    return collect_batch(args, fields, results, pending, lambda brand: fetch_profile(opener, brand))


def collect_batch(args, fields, results, pending, fetch):
    statuses = Counter()
    filled = Counter()
    unreadable = 0
    stopped = False
    source = profile_check_source(args)
    for index, brand in enumerate(pending):
        previous = results.get(brand, {"brand_id": brand})
        if args.offline:
            path = args.html_dir / f"{brand}.html"
            try:
                acquired = extract_profile(path.read_text(encoding="utf-8-sig", errors="replace"), brand, "saved_html")
            except OSError as error:
                acquired = {"status": "read_error", "detail": str(error)}
            if not (args.refresh or args.enrich_profiles) and has_counts(previous) and "status" not in acquired:
                allowed = (*PROFILE_FIELDS, *(f"{field}_source" for field in PROFILE_FIELDS))
                acquired = {key: acquired[key] for key in allowed if key in acquired}
        else:
            acquired = fetch(brand)

        observed_at = datetime.now(timezone.utc).isoformat()
        if args.enrich_profiles:
            row = previous.copy()
            for field in ENRICH_FIELDS:
                if row.get(field) in (None, "") and acquired.get(field) not in (None, ""):
                    row[field] = acquired[field]
                    row[f"{field}_source"] = acquired[f"{field}_source"]
                    if field in LABELS:
                        row[f"{field}_raw"] = acquired[f"{field}_raw"]
                        row[f"{field}_is_exact"] = acquired[f"{field}_is_exact"]
                        row.setdefault("scraped_at", observed_at)
                    filled[field] += 1
            available = sum(row.get(field) not in (None, "") for field in ENRICH_FIELDS)
            status = acquired.get("status")
            if not status:
                status = "complete" if available == len(ENRICH_FIELDS) else ("partial" if available else "not_visible")
            detail = acquired.get("detail", "")
            row.update(
                profile_checked_at=observed_at, profile_check_source=source,
                profile_check_status=status, profile_check_detail=detail,
                profile_check_fields=",".join(ENRICH_FIELDS),
            )
        else:
            if any(metric in acquired for metric in LABELS):
                acquired["scraped_at"] = observed_at
            row = merge_result(previous, acquired)
            status = row["status"]
            detail = row.get("detail", "")
        results[brand] = row
        save_results(args.output, fields, results)

        statuses[status] += 1
        detail = f" ({detail})" if detail else ""
        print(f"{index + 1}/{len(pending)} @{brand}: {status}{detail}", flush=True)
        unreadable = unreadable + 1 if status == "profile_unreadable" else 0
        if not args.offline:
            if status in STOP_STATUSES or unreadable >= 3:
                print("Stopped the online batch. Results were saved through the last attempted profile.", file=sys.stderr)
                if status == "login_required":
                    suggestion = (
                        "Refresh the browser session with --login before resuming."
                        if args.browser_state
                        else "Instagram is requiring sign-in. Resume when public access returns, or use --offline with saved pages."
                    )
                    print(suggestion, file=sys.stderr)
                stopped = True
                break
            if index + 1 < len(pending):
                time.sleep(args.delay)

    if args.enrich_profiles:
        print(
            f"Filled profile names: {filled['profile_name']} | "
            f"Profile text: {filled['profile_text']} | Categories: {filled['category']}"
        )
        print(f"Filled followers: {filled['followers']} | Followees: {filled['followees']} | Posts: {filled['posts']}")
    print(f"Summary: {dict(statuses)} | Output: {args.output}")
    return int(stopped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=SCRAPER_DIR / "brands_in_database.csv")
    parser.add_argument("--output", type=Path, default=RESULT_CSV)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--offline", action="store_true", help="Read saved HTML without accessing the network.")
    source.add_argument("--login", type=Path, nargs="?", const=BROWSER_STATE, metavar="PATH",
                        help="Sign in manually in a graphical Chromium window and save the local session.")
    source.add_argument("--browser-state", type=Path, nargs="?", const=BROWSER_STATE, metavar="PATH",
                        help="Fetch profiles through Chromium using a session saved with --login.")
    source.add_argument("--export-apify", action="store_true", help="Print Apify input JSON for missing profiles.")
    source.add_argument("--import-apify", type=Path, nargs="+", metavar="CSV",
                        help="Fill missing values from one or more Apify profile CSVs.")
    source.add_argument("--clean-data", action="store_true", help="Normalize the result CSV and merge local Apify archives.")
    parser.add_argument("--html-dir", type=Path, default=SCRAPER_DIR / "ig_profile_html")
    parser.add_argument(
        "--categories", type=Path,
        help="Supplement categories from a brand_id/category CSV or an Apify profile CSV.",
    )
    parser.add_argument("--brand", action="append", help="Process a handle from the input. Repeat for more handles.")
    parser.add_argument("--limit", type=int, help="Maximum number of profiles to attempt.")
    parser.add_argument("--delay", type=float, default=8, help="Seconds between online requests (default: 8).")
    parser.add_argument("--refresh", action="store_true", help="Recheck profiles that already have results.")
    parser.add_argument("--include-missing-category", action="store_true",
                        help="Include profiles with complete counts but no category in an Apify export.")
    parser.add_argument("--enrich-profiles", action="store_true",
                        help="Fill blank profile names, bios, categories and counts from Instagram pages.")
    args = parser.parse_args()
    if (args.limit is not None and args.limit < 1) or not (0 <= args.delay < float("inf")):
        parser.error("--limit must be positive and --delay must be finite and nonnegative")
    if any(path and path.resolve() == args.output.resolve() for path in (
        args.input, args.categories, args.browser_state, args.login, *(args.import_apify or ()),
    )):
        parser.error("--output must differ from input and browser state paths")
    if args.include_missing_category and not args.export_apify:
        parser.error("--include-missing-category requires --export-apify")
    if args.enrich_profiles and (args.clean_data or args.import_apify or args.export_apify or args.login):
        parser.error("--enrich-profiles requires public HTML, --offline, or --browser-state")

    try:
        if args.login:
            if args.login.suffix.lower() != ".json":
                parser.error("--login needs a .json path for the browser state")
            save_browser_login(args.login)
            return 0
        if args.browser_state and not args.browser_state.is_file():
            parser.error(f"Browser state not found at {args.browser_state}. Run --login first.")

        import fcntl

        _, rows = read_rows(args.input, ("brand_id",))
        handles = dict.fromkeys(normalize_handle(row["brand_id"]) for row in rows)
        brands = [brand for brand in handles if HANDLE.fullmatch(brand) and brand not in {".", ".."}]
        invalid = [handle for handle in handles if handle and handle not in brands]
        if invalid:
            print(f"Skipped {len(invalid)} invalid brand IDs.", file=sys.stderr)
        if args.brand:
            selected = list(dict.fromkeys(map(normalize_handle, args.brand)))
            if unknown := set(selected).difference(brands):
                parser.error(f"--brand values not in input: {', '.join(sorted(unknown))}")
            brands = selected
        args.output.parent.mkdir(parents=True, exist_ok=True)
        lock_dir = SCRAPER_DIR if args.output.resolve() == RESULT_CSV.resolve() else args.output.parent
        with (lock_dir / (args.output.name + ".lock")).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                parser.exit(1, f"Another scraper is writing {args.output}\n")
            return collect(args, brands)
    except (EOFError, OSError, RuntimeError, ValueError, csv.Error) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    sys.exit(main())
