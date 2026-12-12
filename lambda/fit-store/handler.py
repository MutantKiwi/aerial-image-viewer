"""Store a community georeference for a Retrolens photo.

The viewer POSTs {"v":1,"id":"<asset_id>","c":[[lng,lat] x4],"o":<opacity>}
and the fit becomes visible to everyone else.

Reads never reach this function. The fit is written under fits/ in the bucket
CloudFront already serves, so the viewer fetches
https://imagery.mutant.kiwi/fits/<asset_id>.json same-origin: no CORS, no
per-read Lambda cost. A companion fits/index.json lists every registered id,
so a result list can show its stars with one request instead of one per card.

The index is rebuilt from a listing rather than appended to. That is O(n) per
write, which at this volume is nothing, and it is self-healing: delete a bad
fit from the bucket and it leaves the index on the next write.
"""
import json
import math
import os
import re

import boto3
from botocore.exceptions import ClientError

BUCKET = os.environ.get("BUCKET", "gbf.nz.imagery")
PREFIX = os.environ.get("PREFIX", "fits/")
INDEX_KEY = PREFIX + "index.json"
MAX_BODY = int(os.environ.get("MAX_BODY", "2048"))
MAX_INDEX_PAGES = int(os.environ.get("MAX_INDEX_PAGES", "40"))  # 40k fits

# Retrolens asset ids look like CROWN_8772_K_4.
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")

# Generous box around New Zealand including the Chathams, which sit east of
# the antimeridian and so carry a negative longitude.
LAT_MIN, LAT_MAX = -50.0, -32.0

s3 = boto3.client("s3")


def _resp(code, obj):
    return {
        "statusCode": code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(obj, separators=(",", ":")),
    }


def _valid_lng(v):
    return (160.0 <= v <= 180.0) or (-180.0 <= v <= -170.0)


def _clean_corners(raw):
    """Four [lng, lat] pairs inside New Zealand, or None."""
    if not isinstance(raw, list) or len(raw) != 4:
        return None
    out = []
    for pair in raw:
        if not isinstance(pair, list) or len(pair) != 2:
            return None
        try:
            lng, lat = float(pair[0]), float(pair[1])
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(lng) and math.isfinite(lat)):
            return None
        if not _valid_lng(lng) or not (LAT_MIN <= lat <= LAT_MAX):
            return None
        out.append([round(lng, 7), round(lat, 7)])
    # A degenerate quad would place an invisible or infinite overlay.
    if len({tuple(p) for p in out}) != 4:
        return None
    return out


def _rebuild_index():
    """List the stored fits and write the id manifest the viewer reads."""
    ids, token, pages = [], None, 0
    while pages < MAX_INDEX_PAGES:
        kw = {"Bucket": BUCKET, "Prefix": PREFIX, "MaxKeys": 1000}
        if token:
            kw["ContinuationToken"] = token
        page = s3.list_objects_v2(**kw)
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if not key.endswith(".json") or key == INDEX_KEY:
                continue
            ids.append(key[len(PREFIX):-len(".json")])
        token = page.get("NextContinuationToken")
        pages += 1
        if not page.get("IsTruncated"):
            break
    ids.sort()
    body = json.dumps({"v": 1, "n": len(ids), "ids": ids},
                      separators=(",", ":")).encode()
    s3.put_object(
        Bucket=BUCKET,
        Key=INDEX_KEY,
        Body=body,
        ContentType="application/json",
        # Short: a new star should appear for other people quickly. The
        # individual fits are the cacheable part.
        CacheControl="public, max-age=60",
    )
    return len(ids)


def handler(event, context):
    method = (
        ((event.get("requestContext") or {}).get("http") or {}).get("method") or ""
    ).upper()

    if method == "OPTIONS":
        return {"statusCode": 204, "body": ""}
    if method != "POST":
        return _resp(405, {"error": "POST only"})

    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        import base64
        try:
            body = base64.b64decode(body).decode("utf-8")
        except Exception:
            return _resp(400, {"error": "bad body encoding"})

    # Unauthenticated, so the size cap is the first guard against someone
    # filling the bucket. A fit is a couple of hundred bytes.
    raw_len = len(body.encode("utf-8"))
    if raw_len > MAX_BODY:
        return _resp(413, {"error": "payload too large",
                           "max": MAX_BODY, "got": raw_len})

    try:
        doc = json.loads(body)
    except Exception:
        return _resp(400, {"error": "body must be JSON"})
    if not isinstance(doc, dict):
        return _resp(400, {"error": "body must be an object"})

    asset_id = doc.get("id")
    if not isinstance(asset_id, str) or not ID_RE.match(asset_id):
        return _resp(400, {"error": "bad asset id"})

    corners = _clean_corners(doc.get("c"))
    if corners is None:
        return _resp(400, {"error": "c must be four distinct [lng,lat] pairs in NZ"})

    try:
        opacity = float(doc.get("o", 0.65))
    except (TypeError, ValueError):
        return _resp(400, {"error": "o must be a number"})
    if not (0.05 <= opacity <= 1.0):
        opacity = 0.65

    # Only the fields we promise to store, so nothing extra can be smuggled
    # into an object the viewer will later read back.
    stored = json.dumps(
        {"v": 1, "id": asset_id, "c": corners, "o": round(opacity, 2)},
        separators=(",", ":"),
    ).encode()

    key = PREFIX + asset_id + ".json"
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=key,
            Body=stored,
            ContentType="application/json",
            CacheControl="public, max-age=300",
        )
    except ClientError as err:
        return _resp(500, {"error": "could not store fit",
                           "code": err.response.get("Error", {}).get("Code", "")})

    try:
        total = _rebuild_index()
    except ClientError:
        # The fit itself is saved; a stale index only delays the star.
        total = None

    return _resp(201, {"id": asset_id, "bytes": len(stored), "registered": total})
