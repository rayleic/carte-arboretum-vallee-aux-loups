#!/usr/bin/env python3
"""Discover reusable Wikimedia Commons images for the arboretum catalogue."""

import argparse
import json
import os
import re
import shutil
import time
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "website" / "data" / "plants.geojson"
CATALOGUE = ROOT / "website" / "data" / "photo-catalogue.json"
OVERRIDES = ROOT / "scripts" / "photo-overrides.json"
CATEGORIES = ["Arbre", "Feuille", "Fleur", "Fruit", "Écorce"]
API_URL = "https://commons.wikimedia.org/w/api.php"
PROJECT_URL = "https://github.com/rayleic/carte-arboretum-vallee-aux-loups"
USER_AGENT = f"carte-arboretum-vallee-aux-loups/1.0 ({PROJECT_URL})"
MAX_DEPTH = 2
MAX_CATEGORY_MEMBERS = 500
MAX_RETRIES = 5
TEXT_SEARCH_MAX_RETRIES = 3


class ApiError(Exception):
    def __init__(self, message, code=None, retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def normalize(value):
    value = unicodedata.normalize("NFD", str(value or ""))
    value = "".join(char for char in value if unicodedata.category(char) != "Mn")
    value = re.sub(r"[^\w]+", " ", value.lower(), flags=re.UNICODE)
    return " ".join(value.split())


def clean(value):
    if isinstance(value, list):
        value = " ".join(str(item) for item in value if item)
    return str(value or "").strip()


def strip_html(value):
    return re.sub(r"<[^>]+>", "", clean(value)).replace("&nbsp;", " ").strip()


def source_url_title(source_url):
    url = urllib.parse.urlparse(clean(source_url))
    if "commons.wikimedia.org" not in url.netloc:
        return None
    path = urllib.parse.unquote(url.path)
    marker = "/wiki/File:"
    if marker not in path:
        return None
    return f"File:{path.split(marker, 1)[1]}"


def parse_retry_after(value):
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError):
            return None


def retry_after_seconds(error):
    header = error.headers.get("Retry-After") if getattr(error, "headers", None) else None
    return parse_retry_after(header)


def api_request(params, retries=MAX_RETRIES):
    params = {**params, "format": "json", "maxlag": "5"}
    query = urllib.parse.urlencode(params)
    request = urllib.request.Request(
        f"{API_URL}?{query}",
        headers={"User-Agent": USER_AGENT},
    )
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                data = json.load(response)
        except urllib.error.HTTPError as error:
            retryable = error.code in (429, 503)
            if not retryable or attempt == retries - 1:
                raise ApiError(f"HTTP {error.code}: {error.reason}", retryable=retryable)
            delay = retry_after_seconds(error) or 2 ** attempt
            time.sleep(delay)
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            if attempt == retries - 1:
                raise ApiError(str(error))
            time.sleep(2 ** attempt)
            continue

        if "error" in data:
            error = data["error"]
            code = clean(error.get("code"))
            retryable = code in (
                "maxlag",
                "ratelimited",
                "internal_api_error_db_connection",
                "cirrussearch-too-busy-error",
                "srsearch-error",
            )
            if not retryable or attempt == retries - 1:
                raise ApiError(clean(error.get("info")) or code or "API error", code, retryable)
            retry_after = parse_retry_after(
                error.get("retry-after") or error.get("Retry-After")
            )
            time.sleep(retry_after if retry_after is not None else 2 ** attempt)
            continue
        return data
    raise ApiError("API retry limit reached")


def direct_category(taxon):
    title = f"Category:{taxon}"
    data = api_request({
        "action": "query",
        "titles": title,
        "prop": "categoryinfo",
    })
    page = next(iter(data.get("query", {}).get("pages", {}).values()), {})
    return title if page.get("categoryinfo") is not None else None


def search_categories(taxon):
    data = api_request({
        "action": "query",
        "list": "search",
        "srsearch": taxon,
        "srnamespace": "14",
        "srlimit": "50",
    })
    target = normalize(taxon)
    matches = data.get("query", {}).get("search", [])
    exact = [
        item["title"] for item in matches
        if normalize(item.get("title", "").removeprefix("Category:")) == target
    ]
    if exact:
        return exact[0]
    for item in matches:
        title = item.get("title", "")
        if normalize(title.removeprefix("Category:")) == target:
            return title
    return None


def category_members(category):
    continue_token = None
    while True:
        params = {
            "action": "query",
            "list": "categorymembers",
            "cmtitle": category,
            "cmtype": "file|subcat",
            "cmlimit": str(MAX_CATEGORY_MEMBERS),
        }
        if continue_token:
            params["cmcontinue"] = continue_token
        data = api_request(params)
        yield from data.get("query", {}).get("categorymembers", [])
        continue_token = data.get("continue", {}).get("cmcontinue")
        if not continue_token:
            break


def category_class(category_title):
    title = normalize(category_title.removeprefix("Category:"))
    if any(word in title for word in (
        "leaf", "leaves", "foliage", "feuille", "feuilles", "feuillage"
    )):
        return "Feuille"
    if any(word in title for word in (
        "flower", "flowers", "flowering", "blossom", "blossoms", "bloom",
        "inflorescence", "fleur", "fleurs", "floraison", "en fleur"
    )):
        return "Fleur"
    if "fruit" in title or "fruits" in title:
        return "Fruit"
    if any(word in title for word in ("bark", "ecorce", "cortex")):
        return "Écorce"
    return None


def filename_class(title):
    title = normalize(title)
    if any(word in title for word in ("leaf", "leaves", "foliage", "feuille", "feuilles")):
        return "Feuille"
    if any(word in title for word in (
        "flower", "flowers", "flowering", "blossom", "bloom", "inflorescence",
        "fleur", "fleurs", "floraison"
    )):
        return "Fleur"
    if "fruit" in title:
        return "Fruit"
    if any(word in title for word in ("bark", "ecorce", "cortex")):
        return "Écorce"
    return None


def reusable_license(metadata):
    short_name = clean(metadata.get("LicenseShortName", {}).get("value"))
    usage_terms = clean(metadata.get("UsageTerms", {}).get("value"))
    license_url = clean(metadata.get("LicenseUrl", {}).get("value"))
    combined = f"{short_name} {usage_terms} {license_url}".lower()
    if "public domain" in combined or "cc0" in combined:
        return short_name or usage_terms or license_url
    if "creativecommons" in combined or re.search(r"\bcc[- ]?by", combined):
        return short_name or usage_terms or license_url
    return None


def verify_file(title):
    data = api_request({
        "action": "query",
        "titles": title,
        "prop": "imageinfo",
        "iiprop": "url|extmetadata|mime",
        "iiurlwidth": "1200",
    })
    pages = data.get("query", {}).get("pages", {})
    page = next(iter(pages.values()), {})
    info = (page.get("imageinfo") or [{}])[0]
    metadata = info.get("extmetadata") or {}
    mime = clean(info.get("mime")).lower()
    if not mime:
        return None, "missing MIME metadata", False
    if not mime.startswith("image/"):
        return None, f"non-image MIME: {mime}", True

    licence = reusable_license(metadata)
    if not licence:
        short_name = clean(metadata.get("LicenseShortName", {}).get("value"))
        usage_terms = clean(metadata.get("UsageTerms", {}).get("value"))
        license_url = clean(metadata.get("LicenseUrl", {}).get("value"))
        details = " / ".join(
            value for value in (short_name, usage_terms, license_url) if value
        )
        return None, f"rejected licence: {details or 'missing licence metadata'}", False

    author = strip_html(metadata.get("Artist", {}).get("value"))
    source_url = clean(info.get("descriptionurl"))
    original_url = clean(info.get("url"))
    thumb_url = clean(info.get("thumburl"))
    missing = [
        name for name, value in (
            ("author", author),
            ("source URL", source_url),
            ("original URL", original_url),
            ("thumbnail URL", thumb_url),
        )
        if not value
    ]
    if missing:
        return None, f"missing {'/'.join(missing)}", False

    return {
        "imageUrl": original_url,
        "thumbUrl": thumb_url,
        "author": author,
        "licence": licence,
        "sourceUrl": source_url,
    }, None, False


def validate_existing_photo(photo):
    title = source_url_title(photo.get("sourceUrl"))
    if not title:
        return "unknown", None, "missing Commons source title"
    try:
        verified, reason, non_image = verify_file(title)
    except ApiError as error:
        return "unknown", error, str(error)
    if non_image:
        return "remove", None, reason
    if reason:
        return "unknown", None, reason
    if verified:
        return "valid", None, None
    return "unknown", None, "could not verify"


def taxonomy_candidates(taxon):
    print(f"Looking up exact Commons category: {taxon}", flush=True)
    category = direct_category(taxon)
    if not category:
        print("Direct category title not found; searching category namespace...", flush=True)
        category = search_categories(taxon)
    if not category:
        return [], [], []

    candidates = []
    errors = []
    visited_categories = set()
    visited_files = set()

    def explore(current_category, depth, category_category=None):
        if current_category in visited_categories or depth > MAX_DEPTH:
            return
        visited_categories.add(current_category)
        print(f"Reading category members: {current_category}", flush=True)
        try:
            members = list(category_members(current_category))
        except ApiError as error:
            errors.append(f"{current_category}: {error}")
            return

        for member in members:
            title = clean(member.get("title"))
            if member.get("ns") == 6 and title:
                if title in visited_files:
                    continue
                visited_files.add(title)
                target_category = category_category or "Arbre"
                candidates.append((title, target_category, 3 if category_category is None else 2))
            elif member.get("ns") == 14 and title:
                subcategory = category_class(title)
                if subcategory:
                    explore(title, depth + 1, subcategory)

    explore(category, 0)
    return candidates, [], errors


def text_search_candidates(taxon, category, retries=TEXT_SEARCH_MAX_RETRIES):
    print(f"Text-search fallback: {taxon} / {category}", flush=True)
    query = taxon if category == "Arbre" else f"{taxon} {category}"
    for attempt in range(retries):
        try:
            data = api_request({
                "action": "query",
                "generator": "search",
                "gsrsearch": query,
                "gsrnamespace": "6",
                "gsrlimit": "50",
                "prop": "imageinfo",
                "iiprop": "url|extmetadata",
                "iiurlwidth": "1200",
            })
            break
        except ApiError as error:
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)
    candidates = []
    for page in data.get("query", {}).get("pages", {}).values():
        title = clean(page.get("title"))
        if not title:
            continue
        secondary = filename_class(title)
        if secondary and (category == "Arbre" or secondary != category):
            continue
        candidates.append((title, category, 1))
    return candidates


def deduplicate(photos):
    seen = set()
    result = []
    for photo in photos:
        key = (photo["imageUrl"], photo["sourceUrl"])
        if key not in seen:
            seen.add(key)
            result.append(photo)
    return result[:3]


def taxon_entries(features):
    entries = {}
    for feature in features:
        properties = feature.get("properties") or {}
        genus = clean(properties.get("genre"))
        species = clean(properties.get("espece"))
        cultivar = clean(properties.get("cultivar"))
        variety = clean(properties.get("variete"))
        exact = cultivar or variety
        if genus and species and exact:
            entries.setdefault(normalize(f"{genus} {species} {exact}"), f"{genus} {species} {exact}")
        if genus and species:
            entries.setdefault(normalize(f"{genus} {species}"), f"{genus} {species}")
        if genus:
            entries.setdefault(normalize(genus), genus)
    return entries


def validate_override_photo(photo):
    if not isinstance(photo, dict):
        return None, "invalid manual override"
    required = ("imageUrl", "thumbUrl", "author", "licence", "sourceUrl")
    if not all(clean(photo.get(key)) for key in required):
        return None, "invalid manual override metadata"
    title = source_url_title(photo.get("sourceUrl"))
    if not title:
        return None, "manual override source is not a Commons File URL"
    try:
        verified, reason, non_image = verify_file(title)
    except ApiError as error:
        return None, str(error)
    if non_image:
        return None, reason
    if reason:
        return None, reason
    if not verified:
        return None, "could not verify manual override"
    return photo, None


def report_line(label, value):
    print(f"{label}: {value}")


def atomic_write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    )
    try:
        with temporary:
            json.dump(data, temporary, ensure_ascii=False, indent=2)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary.name, path)
    except Exception:
        try:
            os.unlink(temporary.name)
        except FileNotFoundError:
            pass
        raise


def backup_catalogue(path):
    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup = path.parent / "backups" / f"{path.stem}-{stamp}.json"
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, backup)
    return backup


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--inventory", type=Path, default=INVENTORY)
    parser.add_argument("--catalogue", type=Path, default=CATALOGUE)
    parser.add_argument("--overrides", type=Path, default=OVERRIDES)
    parser.add_argument("--taxon", help="Test only this exact taxon, e.g. 'Acer palmatum'")
    parser.add_argument(
        "--text-search",
        action="store_true",
        help="Explicitly allow bounded Commons text-search fallback",
    )
    args = parser.parse_args()

    inventory = json.loads(args.inventory.read_text(encoding="utf-8"))
    entries = taxon_entries(inventory.get("features", []))
    if args.taxon:
        key = normalize(args.taxon)
        entries = {key: clean(args.taxon)}
    if args.text_search and not args.taxon:
        parser.error("--text-search requires --taxon (targeted searches only)")
    overrides = json.loads(args.overrides.read_text(encoding="utf-8")).get("taxa", {})
    catalogue = {"version": 1, "taxa": {}}
    if args.catalogue.exists():
        catalogue = json.loads(args.catalogue.read_text(encoding="utf-8"))
    catalogue.setdefault("taxa", {})
    if not args.taxon:
        backup = backup_catalogue(args.catalogue)
        if backup:
            print(f"Full-regeneration backup: {backup}", flush=True)
    taxonomy_cache = {}
    verification_cache = {}
    existing_validation_cache = {}
    needs_photos = {}

    for key, taxon in entries.items():
        print(f"\nProcessing taxon: {taxon}", flush=True)
        existing = catalogue["taxa"].get(key, {})
        override = overrides.get(key, {})
        override_photos = override.get("photos", {})
        search_terms = override.get("searchTerms", {})
        result = {category: list(existing.get(category, [])) for category in CATEGORIES}
        rejected = []
        rejected_non_images = []
        errors = []
        successful_empty = []
        failed = []
        deferred_searches = []
        replaced_categories = []
        retained_categories = []
        replaced_images = 0
        retained_images = 0
        removed_images = 0
        newly_discovered_images = 0
        manual_override_images = 0
        removed_non_image_files = []

        for category in CATEGORIES:
            existing_photos = list(existing.get(category, []))
            existing_valid = []
            existing_unknown = []
            existing_removed = []
            existing_errors = []
            for photo in existing_photos:
                cache_key = photo.get("sourceUrl") or photo.get("imageUrl")
                if cache_key not in existing_validation_cache:
                    existing_validation_cache[cache_key] = validate_existing_photo(photo)
                state, error, reason = existing_validation_cache[cache_key]
                if state == "valid":
                    existing_valid.append(photo)
                elif state == "remove":
                    existing_removed.append(photo)
                else:
                    existing_unknown.append(photo)
                    if error:
                        existing_errors.append(f"existing {cache_key}: {error}")
                    elif reason:
                        existing_errors.append(f"existing {cache_key}: {reason}")

            removed_images += len(existing_removed)
            removed_non_image_files.extend(
                photo.get("sourceUrl") or photo.get("imageUrl")
                for photo in existing_removed
            )

            if category in override_photos:
                photos = override_photos[category]
                valid_overrides = []
                override_error = None
                if not isinstance(photos, list):
                    override_error = "invalid manual override list"
                else:
                    for photo in photos:
                        valid, reason = validate_override_photo(photo)
                        if reason:
                            override_error = reason
                            break
                        valid_overrides.append(valid)
                if override_error:
                    errors.append(f"{category}: manual override: {override_error}")
                    failed.append(category)
                    result[category] = deduplicate(existing_valid + existing_unknown)
                    retained_categories.append(category)
                    retained_images += len(result[category])
                    continue
                result[category] = deduplicate(valid_overrides)
                replaced_categories.append(category)
                replaced_images += len(existing_photos)
                manual_override_images += len(result[category])
                continue

            candidates = []
            category_errors = []
            category_errors.extend(existing_errors)
            if taxon not in taxonomy_cache:
                print("Discovering taxonomy candidates...", flush=True)
                try:
                    taxonomy_cache[taxon] = taxonomy_candidates(taxon)
                except ApiError as error:
                    taxonomy_cache[taxon] = ([], [], [str(error)])
            taxonomy, _, taxonomy_errors = taxonomy_cache[taxon]
            candidates.extend(taxonomy)
            category_errors.extend(taxonomy_errors)

            category_candidates = [
                (title, target, relevance)
                for title, target, relevance in candidates
                if target == category
            ]
            if args.text_search and len(category_candidates) < 3:
                fallback = clean(search_terms.get(category))
                try:
                    candidates.extend(text_search_candidates(
                        fallback or taxon,
                        category,
                    ))
                except ApiError as error:
                    category_errors.append(f"text search: {error}")
                    deferred_searches.append(f"{category}: {error}")

            discovered = []
            category_candidates = sorted(
                (
                    (title, target, relevance)
                    for title, target, relevance in candidates
                    if target == category
                ),
                key=lambda item: (-item[2], item[0]),
            )
            print(
                f"Verifying {len(category_candidates)} {category} candidates...",
                flush=True,
            )
            for position, (title, target_category, _) in enumerate(category_candidates, 1):
                print(
                    f"  [{position}/{len(category_candidates)}] {title}",
                    flush=True,
                )
                if title not in verification_cache:
                    try:
                        verification_cache[title] = verify_file(title)
                    except ApiError as error:
                        verification_cache[title] = error
                verified = verification_cache[title]
                if isinstance(verified, ApiError):
                    category_errors.append(f"{title}: {verified}")
                    continue
                photo, reason, non_image = verified
                if non_image:
                    rejected_non_images.append(f"{title}: {reason}")
                elif reason:
                    rejected.append(f"{title}: {reason}")
                if reason:
                    continue
                elif photo:
                    discovered.append(photo)
                if len(discovered) == 3:
                    break

            category_complete = not category_errors and not existing_unknown
            if category_complete:
                result[category] = deduplicate(discovered)
                replaced_categories.append(category)
                replaced_images += len(existing_photos)
                newly_discovered_images += len(discovered)
                if not discovered:
                    successful_empty.append(category)
            else:
                result[category] = deduplicate(existing_valid + existing_unknown)
                retained_categories.append(category)
                retained_images += len(result[category])
                failed.append(category)
                errors.extend(category_errors)
                if existing_unknown:
                    errors.extend(
                        f"{category}: existing photo not MIME-validated"
                        for _ in existing_unknown
                    )

        catalogue["taxa"][key] = {
            category: deduplicate(result[category])
            for category in CATEGORIES
            if result[category]
        }

        print("\nREPORT")
        report_line("Taxon", taxon)
        report_line("Category results", ", ".join(
            f"{category}={len(result[category])}" for category in CATEGORIES
        ))
        report_line("Empty categories", ", ".join(
            category for category in CATEGORIES if not result[category]
        ) or "none")
        report_line("Successful empty searches", ", ".join(successful_empty) or "none")
        report_line("Failed searches", ", ".join(failed) or "none")
        report_line("Deferred text searches", "; ".join(deferred_searches) or "none")
        report_line("Needing photos", ", ".join(
            category for category in CATEGORIES if not result[category]
        ) or "none")
        missing_categories = [
            category for category in CATEGORIES if not result[category]
        ]
        if missing_categories:
            needs_photos[taxon] = missing_categories
        report_line("Replaced categories", ", ".join(replaced_categories) or "none")
        report_line("Replaced images", replaced_images)
        report_line("Retained categories", ", ".join(retained_categories) or "none")
        report_line("Retained images", retained_images)
        report_line("Removed non-image images", removed_images)
        report_line("Removed non-image files", "; ".join(
            str(value) for value in removed_non_image_files
        ) or "none")
        report_line("Newly discovered images", newly_discovered_images)
        report_line("Manual override images", manual_override_images)
        report_line("Rejected licences/metadata", "; ".join(rejected) or "none")
        report_line("Rejected non-image files", "; ".join(rejected_non_images) or "none")
        report_line("Errors", "; ".join(errors) or "none")

        atomic_write_json(args.catalogue, catalogue)
        print(f"Checkpoint saved: {args.catalogue}", flush=True)

    print("\nTAXA/CATEGORIES NEEDING PHOTOS")
    if needs_photos:
        for taxon, categories in needs_photos.items():
            report_line(taxon, ", ".join(categories))
    else:
        report_line("None", "all categories have photos")

    args.catalogue.parent.mkdir(parents=True, exist_ok=True)
    print(f"\nCatalogue written to {args.catalogue}")


if __name__ == "__main__":
    main()
