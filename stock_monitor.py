#!/usr/bin/env python3
"""Apple US pickup monitor. Python 3.9+, standard library only."""

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import random
import re
import smtplib
import ssl
import tempfile
import time
from typing import Optional
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent
SHOP = "https://www.apple.com/shop/"
PART_NUMBER = re.compile(r"[A-Z0-9]+/[A-Z]")
ENDPOINT = "https://www.apple.com/shop/retail/pickup-message"
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 3
LOG = logging.getLogger("stock")


class CheckError(Exception):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


def retry_after_seconds(value):
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0


def fetch(url, accept="application/json"):
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15",
        "Accept": accept,
        "Referer": SHOP,
        "Cache-Control": "no-cache",
    })
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise CheckError(f"Apple returned HTTP {exc.code}; inventory is UNKNOWN",
                         retry_after_seconds(exc.headers.get("Retry-After"))) from exc
    except (OSError, HTTPException, ValueError) as exc:
        raise CheckError(f"Apple request failed ({type(exc).__name__}). Inventory is unknown.") from exc


class ProductParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.collecting = False
        self.buffer = []
        self.documents = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self.collecting = True
            self.buffer = []

    def handle_data(self, data):
        if self.collecting:
            self.buffer.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.collecting:
            self.collecting = False
            try:
                self.documents.append(json.loads("".join(self.buffer)))
            except ValueError:
                pass


def normalized(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


@dataclass(frozen=True)
class Product:
    part: str
    name: Optional[str]
    url: str


def product_documents(value):
    if isinstance(value, list):
        for item in value:
            yield from product_documents(item)
    elif isinstance(value, dict):
        if value.get("@type") == "Product":
            yield value
        for key in ("@graph", "hasVariant", "mainEntity"):
            if key in value:
                yield from product_documents(value[key])


def resolve_product(html, url):
    """Require one unambiguous product across the page's structured data."""
    parser = ProductParser()
    parser.feed(html)
    matches = set()
    for doc in product_documents(parser.documents):
        name = doc.get("name")
        offers = doc.get("offers") or [doc]
        if isinstance(offers, dict):
            offers = [offers]
        if not isinstance(name, str) or not normalized(name) or not isinstance(offers, list):
            raise CheckError("Malformed product data. Supply the exact part number instead.")
        for offer in offers:
            if not isinstance(offer, dict):
                raise CheckError("Malformed product offer.")
            sku = offer.get("sku", doc.get("sku"))
            part = sku.partition("+")[0] if isinstance(sku, str) else ""
            if not PART_NUMBER.fullmatch(part):
                raise CheckError("Missing or invalid SKU. Supply the exact part number instead.")
            matches.add(Product(part, name, url))
    if len(matches) != 1:
        raise CheckError("Expected one product variant. Use its exact Apple part number or a more specific URL.")
    return matches.pop()


def product_spec(value):
    value = value.strip()
    if PART_NUMBER.fullmatch(value.upper()):
        return value.upper()
    if not re.fullmatch(r"https://www\.apple\.com/shop/(?:buy-[\w-]+|product)/[\w./%-]+", value, re.ASCII):
        raise ValueError("Use an Apple US product URL without a query or fragment, or a part number such as MFHP4LL/A")
    if ".." in urllib.parse.unquote(value).split("/"):
        raise ValueError("Invalid product path")
    return value


def get_product(spec):
    if PART_NUMBER.fullmatch(spec):
        return Product(spec, None, SHOP + "product/" + spec)
    return resolve_product(fetch(spec, "text/html"), spec)


def parse_stores(payload, part, product_name=None):
    """Fail closed on schema changes; only explicit pickupDisplay='available' alerts."""
    try:
        stores = payload["body"]["stores"]
        if not isinstance(stores, list) or not stores:
            raise ValueError("no stores returned")
        result = {}
        for store in stores:
            info = store["partsAvailability"][part]
            status = info["pickupDisplay"]
            if status not in {"available", "unavailable", "ineligible"}:
                raise ValueError(f"unrecognized pickup status: {status!r}")
            title = info.get("messageTypes", {}).get("regular", {}).get("storePickupProductTitle", "")
            if info.get("partNumber", part) != part:
                raise ValueError("mismatched part number")
            if title and product_name and normalized(title) != normalized(product_name):
                raise ValueError(f"unexpected product title: {title!r}")
            store_id = store["storeNumber"]
            if not isinstance(store_id, str) or not store_id or store_id in result:
                raise ValueError("missing or duplicate store ID")
            if not isinstance(title, str) or not isinstance(store["storeName"], str):
                raise ValueError("invalid product or store name")
            result[store_id] = {
                "title": title,
                "id": store_id,
                "name": store["storeName"],
                "available": status == "available",
                "message": info.get("pickupSearchQuote", status),
                "distance": store.get("storeDistanceWithUnit", ""),
            }
        return result
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise CheckError(f"Unexpected Apple pickup response ({exc}); inventory is UNKNOWN") from exc


def fetch_pickup(parts, postal_code):
    params = {"pl": "true", "mts.0": "regular", "location": postal_code}
    params.update({f"parts.{i}": part for i, part in enumerate(parts)})
    query = urllib.parse.urlencode(params)
    try:
        payload = json.loads(fetch(ENDPOINT + "?" + query))
    except ValueError as exc:
        raise CheckError("Apple returned non-JSON data; inventory is UNKNOWN") from exc
    try:
        if payload["head"]["status"] not in (200, "200"):
            raise ValueError("Apple reported an unsuccessful pickup search")
        if payload["body"]["location"] != postal_code:
            raise ValueError("response did not confirm the requested ZIP")
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckError(f"Unexpected Apple pickup response ({exc}); inventory is UNKNOWN") from exc
    return payload


def load_env(path):
    """Simple KEY=value file. No shell evaluation or variable expansion."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator:
            raise ValueError(f"Invalid line in {path.name}; expected KEY=value")
        key = key.strip()
        if key in {"PICKUP_ZIP", "PICKUP_PRODUCTS", "PICKUP_STORES", "PICKUP_INTERVAL",
                   "PICKUP_DATA_DIR", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD",
                   "SMTP_FROM", "ALERT_TO", "SLACK_WEBHOOK_URL"}:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key, value)


def mail_settings():
    required = ["SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "ALERT_TO"]
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise ValueError("Set these in .env first: " + ", ".join(missing))
    try:
        port = int(os.environ.get("SMTP_PORT") or "465")
    except ValueError:
        raise ValueError("SMTP_PORT must be 465 or 587") from None
    if port not in (465, 587):
        raise ValueError("Use SMTP_PORT=465 (TLS) or 587 (STARTTLS)")
    return port


def send_email(subject, body):
    try:
        deliver_email(subject, body)
    except (OSError, smtplib.SMTPException, ValueError, RuntimeError) as exc:
        # Server replies can contain addresses or authentication details.
        raise CheckError(f"Email delivery failed ({type(exc).__name__}). Check SMTP settings.") from None


def deliver_email(subject, body):
    port = mail_settings()
    msg = EmailMessage()
    msg["From"] = os.environ.get("SMTP_FROM") or os.environ["SMTP_USER"]
    msg["To"] = os.environ["ALERT_TO"]
    msg["Subject"] = subject
    msg.set_content(body)
    context = ssl.create_default_context()
    host = os.environ["SMTP_HOST"]
    client = (smtplib.SMTP_SSL(host, port, timeout=20, context=context)
              if port == 465 else smtplib.SMTP(host, port, timeout=20))
    with client as smtp:
        if port == 587:
            smtp.starttls(context=context)
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        refused = smtp.send_message(msg)
        if refused:
            raise RuntimeError("SMTP refused one or more recipients")


def slack_webhook_url():
    url = os.environ.get("SLACK_WEBHOOK_URL", "")
    if not re.fullmatch(r"https://hooks\.slack(?:-gov)?\.com/services/[\w-]+/[\w-]+/[\w-]+", url, re.ASCII):
        raise ValueError("Set SLACK_WEBHOOK_URL in .env to a Slack incoming webhook URL.")
    return url


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send_slack(subject, body):
    request = urllib.request.Request(slack_webhook_url(), method="POST", headers={
        "Content-Type": "application/json; charset=utf-8",
    }, data=json.dumps({
        "text": subject + "\n\n" + body,
        "unfurl_links": False,
        "unfurl_media": False,
    }).encode("utf-8"))
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
            if response.status != 200 or response.read(128).strip() != b"ok":
                raise CheckError("Slack did not confirm delivery.")
    except urllib.error.HTTPError as exc:
        raise CheckError(f"Slack rejected the alert (HTTP {exc.code}).",
                         retry_after_seconds(exc.headers.get("Retry-After"))) from None
    except (OSError, HTTPException, ValueError):
        # An HTTP exception can include the secret webhook URL.
        raise CheckError("Could not reach the Slack webhook.") from None


def notify_changes(stores, state, notify, *, product_name, product_url):
    # Keep absent stores unchanged: omission/error is not an out-of-stock observation.
    new = [s for sid, s in stores.items() if s["available"] and not state.get(sid, False)]
    if new:
        lines = [datetime.now(timezone.utc).isoformat(), ""]
        lines += [f"Apple {s['name']} ({s['id']}) — {s['message']} {s['distance']}" for s in new]
        lines += ["", product_url, "", "Confirm availability and reserve pickup on Apple.com before traveling."]
        store_names = ", ".join(s["name"] for s in new)
        notify(f"Apple pickup available: {product_name} at {store_names}", "\n".join(lines))
    # Commit only AFTER notification succeeds. Failed delivery is retried next check.
    state.update({sid: s["available"] for sid, s in stores.items()})
    return new


def save_state(path, state):
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix="state-", suffix=".tmp", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            json.dump(state, handle, indent=2)
            handle.write("\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def load_stock_state(path):
    if not path.exists():
        return {}
    saved = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(saved, dict) and isinstance(saved.get("part"), str):
        saved = {"parts": {saved["part"]: saved.get("stores", {})}}
    parts = saved.get("parts") if isinstance(saved, dict) else None
    if not isinstance(parts, dict) or any(
        not isinstance(stores, dict) or not all(isinstance(flag, bool) for flag in stores.values())
        for stores in parts.values()
    ):
        raise ValueError("Invalid alert history. Check the state file in your data directory.")
    return parts


def split_list(value):
    return [item.strip() for item in value.split(",") if item.strip()]


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, help="Settings file (default: .env beside the script)")
    parser.add_argument("--zip", help="Five-digit US ZIP code")
    parser.add_argument("--product", action="append", help="Apple US product URL or part number. Repeat for more variants.")
    parser.add_argument("--stores", help="Comma-separated store IDs from a one-time check")
    parser.add_argument("--interval", type=float, help="Seconds between checks (30–3600, default 60)")
    parser.add_argument("--data-dir", type=Path, help="Directory for rotating logs and alert history")
    modes = parser.add_mutually_exclusive_group()
    for mode, description in [
        ("once", "Check once and exit (default)"),
        ("log-only", "Watch continuously and print alerts locally"),
        ("slack", "Watch continuously and send Slack alerts"),
        ("email", "Watch continuously and send email alerts"),
        ("test-slack", "Send a labeled Slack test and exit"),
        ("test-email", "Send a labeled test email and exit"),
    ]:
        modes.add_argument("--" + mode, dest="mode", action="store_const", const=mode, help=description)
    parser.set_defaults(mode="once")
    args = parser.parse_args(argv)
    if args.env_file and not args.env_file.is_file():
        parser.error("The requested settings file does not exist")
    load_env(args.env_file or ROOT / ".env")
    if args.mode.startswith("test-"):
        return args
    if args.zip is None:
        args.zip = os.environ.get("PICKUP_ZIP", "")
    if not re.fullmatch(r"[0-9]{5}", args.zip):
        parser.error("Supply a five-digit US ZIP with --zip or PICKUP_ZIP")
    if args.interval is None:
        try:
            args.interval = float(os.environ.get("PICKUP_INTERVAL") or 60)
        except ValueError:
            parser.error("PICKUP_INTERVAL must be a number")
    if not 30 <= args.interval <= 3600:
        parser.error("Use an interval between 30 and 3600 seconds")
    specs = args.product or split_list(os.environ.get("PICKUP_PRODUCTS", ""))
    if not specs:
        parser.error("Supply at least one --product or set PICKUP_PRODUCTS")
    try:
        args.products = list(dict.fromkeys(product_spec(spec) for spec in specs))
    except ValueError as exc:
        parser.error(str(exc))
    stores = args.stores if args.stores is not None else os.environ.get("PICKUP_STORES", "")
    args.stores = {item.upper() for item in split_list(stores)}
    args.data_dir = (args.data_dir or Path(os.environ.get("PICKUP_DATA_DIR") or ROOT / ".pickup")).expanduser()
    return args


def log_alert(subject, body):
    LOG.warning("%s\n%s", subject, body)


def report_product(payload, product, selected, notify, state, state_file):
    stores = parse_stores(payload, product.part, product.name)
    if selected:
        missing = selected - stores.keys()
        if missing:
            raise CheckError("Requested store IDs missing from this search: " + ", ".join(sorted(missing)))
        stores = {sid: store for sid, store in stores.items() if sid in selected}
    title = product.name or next((s["title"] for s in stores.values() if s["title"]), "")
    label = f"{title} ({product.part})" if title else product.part
    for store in stores.values():
        LOG.info("%s | %s | %s | %s | %s | %s", store["id"], store["name"], store["distance"],
                 "AVAILABLE" if store["available"] else "unavailable", store["message"], label)
    if notify is None:
        return
    previous = state.get(product.part, {})
    current = previous.copy()
    new = notify_changes(stores, current, notify, product_name=label, product_url=product.url)
    if current != previous:
        state[product.part] = current
        if state_file:
            save_state(state_file, {"parts": state})
    if new and state_file:
        LOG.info("Alert accepted for %s.", label)


def check(args, resolved, notify, state, state_file):
    errors = []
    products = {}
    for spec in args.products:
        try:
            if spec not in resolved:
                resolved[spec] = get_product(spec)
            product = resolved[spec]
            # Prefer the verified page title when both a URL and its SKU were supplied.
            if product.name or product.part not in products:
                products[product.part] = product
        except CheckError as exc:
            errors.append(exc)
    if products:
        try:
            payload = fetch_pickup(products.keys(), args.zip)
        except CheckError as exc:
            errors.append(exc)
        else:
            for product in products.values():
                try:
                    report_product(payload, product, args.stores, notify, state, state_file)
                except CheckError as exc:
                    errors.append(CheckError(f"{product.part}: {exc}", exc.retry_after))
    for error in errors:
        LOG.error("%s", error)
    return errors


def watch(args):
    state_file = None
    notify = None
    if args.mode == "slack":
        slack_webhook_url()
        notify = send_slack
        state_file = args.data_dir / f"state-slack-{args.zip}.json"
    elif args.mode == "email":
        mail_settings()
        notify = send_email
        state_file = args.data_dir / f"state-{args.zip}.json"
    elif args.mode == "log-only":
        notify = log_alert
    state = load_stock_state(state_file) if state_file else {}
    resolved = {}
    failures = 0
    while True:
        start = time.monotonic()
        errors = check(args, resolved, notify, state, state_file)
        if args.mode == "once":
            return int(bool(errors))
        if errors:
            failures += 1
            backoff = min(900, args.interval * 2 ** min(failures, 10))
            delay = max(args.interval, backoff, *(error.retry_after for error in errors))
            LOG.warning("Retrying in %.0f seconds.", delay)
        else:
            failures = 0
            delay = max(0, args.interval - (time.monotonic() - start))
        time.sleep(delay + random.uniform(0, 2))


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.mode in ("test-slack", "test-email"):
        send = send_slack if args.mode == "test-slack" else send_email
        send("TEST: Apple pickup monitor", "This message tests delivery. No stock check was made.")
        LOG.info("Test message accepted.")
        return 0
    if args.mode == "once":
        return watch(args)
    args.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(RotatingFileHandler(args.data_dir / f"monitor-{args.zip}.log", maxBytes=LOG_MAX_BYTES,
                             backupCount=LOG_BACKUPS, encoding="utf-8")) as handler:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(handler)
        try:
            return watch(args)
        finally:
            LOG.removeHandler(handler)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nStopped.")
    except (CheckError, ValueError, OSError) as exc:
        raise SystemExit(f"Monitor stopped: {exc}")
