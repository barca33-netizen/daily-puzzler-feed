#!/usr/bin/env python3
"""Build five colour-by-number puzzles from licensed Wikimedia Commons images."""

from __future__ import annotations

import hashlib
import html
import io
import json
import random
import re
import shutil
import tempfile
import time
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageFilter, ImageOps
from skimage.segmentation import find_boundaries, slic

API = "https://commons.wikimedia.org/w/api.php"
RAW_ROOT = "https://raw.githubusercontent.com/barca33-netizen/daily-puzzler-feed/main/feed"
OUT = Path("feed")
SIZE = 720
REGIONS = 760
COLOURS = 120
TOPICS = [
    ("Wildlife Portrait", "wildlife animal"),
    ("Woodland Scene", "forest animal"),
    ("Ocean Life", "underwater animal"),
    ("Garden Life", "bird butterfly flowers"),
    ("Countryside", "countryside animal"),
    ("Big Cats", "lion tiger leopard"),
    ("Mountain Wildlife", "mountain wildlife"),
    ("Tropical Nature", "tropical bird animal"),
]


# Category browsing does not depend on Commons' CirrusSearch backend.
FALLBACK_CATEGORIES = {
    "Woodland Scene": "Featured pictures of forests",
    "Ocean Life": "Quality images of underwater photography",
    "Garden Life": "Quality images of flowers",
    "Countryside": "Featured pictures of landscapes",
    "Mountain Wildlife": "Featured pictures of mountains",
}
GENERAL_CATEGORY = "Quality images of nature"
IMAGE_PARAMS = {
    "action": "query",
    "prop": "imageinfo",
    "iiprop": "url|extmetadata|mime|size",
    "iiurlwidth": 1600,
    "format": "json",
    "formatversion": 2,
    "origin": "*",
    "maxlag": 5,
}


USER_AGENT = "DailyPuzzler/1.1 (https://github.com/barca33-netizen/daily-puzzler-feed)"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT})
RETRY_DELAYS = (15, 30, 60)
MAX_RETRY_WAIT = 180
REQUEST_INTERVAL = 6
_last_request = None


class CommonsError(RuntimeError):
    pass


class CommonsThrottled(RuntimeError):
    """Stop the build without further requests when Commons remains overloaded."""


def pace():
    global _last_request
    now = time.monotonic()
    if _last_request is not None:
        time.sleep(max(0, REQUEST_INTERVAL - (now - _last_request)))
    _last_request = time.monotonic()


def retry_delay(response, attempt):
    delay = RETRY_DELAYS[attempt]
    header = response.headers.get("Retry-After")
    if header:
        try:
            seconds = int(header)
        except ValueError:
            try:
                until = parsedate_to_datetime(header)
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                seconds = (until - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                seconds = 0
        delay = max(delay, seconds)
    return delay


def commons_request(url, *, json_response=False, **kwargs):
    for attempt in range(len(RETRY_DELAYS) + 1):
        pace()
        response = SESSION.get(url, **kwargs)
        retryable = response.status_code in (429, 502, 503, 504)
        data = None
        if not retryable:
            try:
                response.raise_for_status()
                if not json_response:
                    return response
                data = response.json()
                retryable = data.get("error", {}).get("code") in ("maxlag", "ratelimited")
                if not retryable:
                    return data
            finally:
                # For image downloads, keep only a successful response open.
                if json_response or response.status_code >= 400:
                    response.close()

        reason = (data or {}).get("error", {}).get("code", response.status_code)
        response.close()
        if attempt == len(RETRY_DELAYS):
            raise CommonsThrottled(f"Commons still overloaded ({reason}); keeping the previous feed")
        delay = retry_delay(response, attempt)
        if delay > MAX_RETRY_WAIT:
            raise CommonsThrottled(f"Commons requested a {delay:.0f}s wait; keeping the previous feed")
        print(f"Commons temporarily unavailable ({reason}); waiting {delay:.0f}s before retry", flush=True)
        time.sleep(delay)
    raise AssertionError("unreachable")


def get_json(url: str, **params):
    return commons_request(url, json_response=True, params=params, timeout=35)


def download(url: str) -> Image.Image:
    with commons_request(url, timeout=45, stream=True) as response:
        content = response.raw.read(14_000_001)
    if len(content) > 14_000_000:
        raise ValueError("image too large")
    image = Image.open(io.BytesIO(content))
    image.load()
    return ImageOps.exif_transpose(image).convert("RGB")


def commons_pages(**params):
    data = get_json(API, **IMAGE_PARAMS, **params)
    if "error" in data:
        error = data["error"]
        raise CommonsError(f"{error.get('code', 'unknown')}: {error.get('info', '')}")
    pages = data.get("query", {}).get("pages", [])
    if not isinstance(pages, list):
        raise CommonsError("Unexpected Commons pages format")
    return pages, data.get("continue", {})


def licensed_images(pages):
    results = []
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        metadata = info.get("extmetadata") or {}
        license_name = (metadata.get("LicenseShortName") or {}).get("value", "")
        normalized = license_name.lower().replace("-", "").replace(" ", "")
        if not (
            "publicdomain" in normalized
            or "cc0" in normalized
            or normalized == "pdm"
            or normalized.startswith("ccby")
        ):
            continue
        image_url = info.get("thumburl") or info.get("url")
        if (
            page.get("pageid") is None
            or not image_url
            or not str(info.get("mime", "")).startswith("image/")
            or min(info.get("width") or 0, info.get("height") or 0) < 450
        ):
            continue

        def clean(field: str, fallback: str = "") -> str:
            value = (metadata.get(field) or {}).get("value", fallback)
            value = re.sub(r"<[^>]+>", " ", value)
            return " ".join(html.unescape(value).split())

        results.append({
            "id": str(page.get("pageid")),
            "url": image_url,
            "title": clean("ImageDescription", page.get("title", "")),
            "creator": clean("Artist", "Unknown"),
            "license": license_name,
            "license_url": (metadata.get("LicenseUrl") or {}).get("value", ""),
            "foreign_landing_url": f"https://commons.wikimedia.org/?curid={page.get('pageid')}",
            "provider": "Wikimedia Commons",
        })
    return results


def candidates(category, query, seed, category_cache, diagnostics):
    def pool(name, params, limit):
        results = []
        continuation = {}
        complete = True
        for _ in range(limit):
            try:
                pages, continuation = commons_pages(**params, **continuation)
            except (requests.RequestException, CommonsError, ValueError) as exc:
                diagnostics.append(f"{name}: {exc}")
                print(diagnostics[-1], flush=True)
                complete = False
                break
            batch = licensed_images(pages)
            diagnostics.append(f"{name}: {len(pages)} returned, {len(batch)} eligible")
            print(diagnostics[-1], flush=True)
            results.extend(batch)
            if not continuation:
                break
        return results, complete

    seen = set()
    rng = random.Random(seed)
    search, _ = pool(f"Search {query!r}", {
        "generator": "search",
        "gsrsearch": f"{query} filetype:bitmap",
        "gsrnamespace": 6,
        "gsrlimit": 35,
    }, 1)
    rng.shuffle(search)
    for source in search:
        if source["id"] not in seen:
            seen.add(source["id"])
            yield source, category

    preferred = FALLBACK_CATEGORIES.get(category)
    for name in dict.fromkeys((preferred, GENERAL_CATEGORY)):
        if not name:
            continue
        if name not in category_cache:
            sources, complete = pool(f"Category {name!r}", {
                "generator": "categorymembers", "gcmtitle": f"Category:{name}",
                "gcmtype": "file", "gcmlimit": 30,
            }, 2)
            if complete or sources:
                category_cache[name] = sources
        else:
            sources = category_cache[name]
        sources = list(sources)
        rng.shuffle(sources)
        for source in sources:
            if source["id"] not in seen:
                seen.add(source["id"])
                yield source, category if name == preferred else "Nature"



def prepare(image: Image.Image) -> np.ndarray:
    width, height = image.size
    if min(width, height) < 450:
        raise ValueError("source resolution too small")
    side = min(width, height)
    left = (width - side) // 2
    top = (height - side) // 2
    image = image.crop((left, top, left + side, top + side)).resize((SIZE, SIZE), Image.Resampling.LANCZOS)
    image = image.filter(ImageFilter.MedianFilter(3))
    return np.asarray(image, dtype=np.uint8)


def palette_for(means: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    sample = Image.fromarray(means.reshape(1, len(means), 3).astype(np.uint8), "RGB")
    quantized = sample.quantize(colors=min(COLOURS, len(means)), method=Image.Quantize.MEDIANCUT)
    raw_palette = np.asarray(quantized.getpalette()[: COLOURS * 3], dtype=np.uint8).reshape(-1, 3)
    used = np.unique(np.asarray(quantized))
    palette = raw_palette[used]
    distances = ((means[:, None, :].astype(np.int32) - palette[None, :, :].astype(np.int32)) ** 2).sum(axis=2)
    return palette, distances.argmin(axis=1)


def convert(source: dict, target: Path, day_seed: int, slot: int, category: str) -> dict:
    image = prepare(download(source["url"]))
    labels = slic(image, n_segments=REGIONS, compactness=14, sigma=1.1, start_label=1, channel_axis=-1)
    ids = np.unique(labels)
    if len(ids) < 420:
        raise ValueError("not enough useful regions")

    means = np.array([image[labels == region_id].mean(axis=0) for region_id in ids])
    palette, assignments = palette_for(means)
    order = list(range(len(palette)))
    random.Random(day_seed + slot * 7919).shuffle(order)
    remap = {old: new for new, old in enumerate(order)}
    shuffled_palette = palette[order]
    assignments = np.array([remap[int(x)] for x in assignments])

    complete = np.zeros_like(image)
    mask = np.zeros_like(image)
    regions = []
    for index, region_id in enumerate(ids):
        pixels = labels == region_id
        complete[pixels] = shuffled_palette[assignments[index]]
        encoded = int(region_id)
        mask[pixels] = ((encoded >> 16) & 255, (encoded >> 8) & 255, encoded & 255)
        yy, xx = np.where(pixels)
        regions.append({
            "id": encoded,
            "colour": int(assignments[index]),
            "x": round(float(xx.mean() / SIZE), 6),
            "y": round(float(yy.mean() / SIZE), 6),
            "area": int(len(xx)),
        })

    edges = find_boundaries(labels, mode="thick")
    blank = np.full_like(image, 255)
    blank[edges] = (35, 42, 61)
    target.mkdir(parents=True, exist_ok=True)
    Image.fromarray(blank).save(target / "blank.png", optimize=True)
    Image.fromarray(complete).save(target / "complete.png", optimize=True)
    Image.fromarray(mask).save(target / "mask.png", optimize=True)

    metadata = {
        "palette": shuffled_palette.astype(int).tolist(),
        "regions": regions,
        "source": {
            "title": source.get("title") or category,
            "creator": source.get("creator") or "Unknown",
            "license": source.get("license", "").upper(),
            "licenseUrl": source.get("license_url") or "",
            "pageUrl": source.get("foreign_landing_url") or source.get("url"),
            "provider": source.get("provider") or source.get("source") or "Openverse",
        },
    }
    (target / "meta.json").write_text(json.dumps(metadata, separators=(",", ":")), encoding="utf-8")
    title = source.get("title") or category
    return {
        "id": hashlib.sha256(f"{date.today()}:{source.get('id', title)}".encode()).hexdigest()[:16],
        "title": title[:70],
        "subtitle": f"{category} • {len(regions)} shaped regions • {len(shuffled_palette)} colours",
        "path": target.name,
        "source": metadata["source"],
    }


def main():
    today = date.today().isoformat()
    seed = int(today.replace("-", ""))
    rng = random.Random(seed)
    topics = rng.sample(TOPICS, 5)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".puzzler-", dir=OUT.parent) as temp:
        staging = Path(temp)
        day_dir = staging / today
        entries = []
        used = set()
        category_cache = {}
        for slot, (category, query) in enumerate(topics, 1):
            errors, diagnostics = [], []
            for source, label in candidates(category, query, seed + slot, category_cache, diagnostics):
                source_id = source["id"]
                if source_id in used:
                    continue
                item_dir = day_dir / f"picture-{slot}"
                try:
                    entry = convert(source, item_dir, seed, slot, label)
                except CommonsThrottled:
                    raise
                except Exception as exc:
                    errors.append(f"{source_id}: {exc}")
                    shutil.rmtree(item_dir, ignore_errors=True)
                    continue
                entry["baseUrl"] = f"{RAW_ROOT}/{today}/{item_dir.name}"
                entries.append(entry)
                used.add(source_id)
                break
            else:
                raise RuntimeError(
                    f"Could not build slot {slot} ({category}); "
                    f"selection: {diagnostics}; conversion: {errors[-5:]}"
                )

        manifest = {"schema": 1, "date": today, "generatedAt": f"{today}T00:05:00Z", "pictures": entries}
        payload = json.dumps(manifest, indent=2)
        (day_dir / "manifest.json").write_text(payload, encoding="utf-8")
        staged_current = staging / "current.json"
        staged_current.write_text(payload, encoding="utf-8")
        OUT.mkdir(exist_ok=True)
        published_day = OUT / today
        previous_day = staging / "previous"
        if published_day.exists():
            published_day.rename(previous_day)
        try:
            day_dir.rename(published_day)
            try:
                staged_current.replace(OUT / "current.json")
            except OSError:
                shutil.rmtree(published_day)
                raise
        except OSError:
            if previous_day.exists():
                previous_day.rename(published_day)
            raise
    dated = sorted(p for p in OUT.iterdir() if p.is_dir())
    for old in dated[:-14]:
        shutil.rmtree(old)


if __name__ == "__main__":
    main()

