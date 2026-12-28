import urllib.request
import urllib.error
import json
import re
import time
import ssl
import os
import hashlib
import base64
from datetime import datetime, timezone
from typing import Any, Optional

# HTTP cache lifetimes in seconds. Each caller picks the one that fits the
# data it asks for. Live data (results, live scores, odds) is not cached at
# all: those callers pass use_cache=False.
CACHE_TTL_REFERENCE_LISTS = 24 * 60 * 60  # team and league lists
CACHE_TTL_SEASON_FIXTURES = 6 * 60 * 60  # season schedules (kickoff moves, postponements)
DEFAULT_CACHE_TTL = CACHE_TTL_SEASON_FIXTURES

# API keys that travel in URLs: query parameters such as The Odds API's
# apiKey, and TheSportsDB v1's /api/v1/json/<key>/<endpoint> path segment.
_SECRET_QUERY_PARAM = re.compile(
    r"(?i)([?&](?:api_?key|key|token|access_token|api_token)=)[^&#\s'\"]+"
)
_SECRET_JSON_PATH_SEGMENT = re.compile(r"(/json/)[^/?#\s'\"]+(?=/)")


def redact_secrets(text: Any) -> str:
    """Mask API keys carried in URLs so the text is safe to print or log."""
    text = _SECRET_QUERY_PARAM.sub(r"\1***", str(text))
    return _SECRET_JSON_PATH_SEGMENT.sub(r"\1***", text)


def _get_cache_path(url: str, headers: dict = None) -> str:
    """Return the cache file path for a request.

    The file name is the request hash behind a date prefix. An existing file
    for the same hash is reused whatever its date, so a refetch overwrites
    the old entry in place, including entries written before the TTL
    existed, which also held the request URL and headers. Whether an entry
    is still fresh is decided by its fetched_at, not by the prefix.
    """
    # Serialize headers deterministically
    headers_str = json.dumps(headers or {}, sort_keys=True)
    hash_input = f"{url}||{headers_str}".encode('utf-8')
    h = hashlib.md5(hash_input).hexdigest()
    
    cache_dir = os.path.join("backend", "data", "cache")
    if os.path.exists(cache_dir):
        for filename in os.listdir(cache_dir):
            if filename.endswith(f"_{h}.json"):
                return os.path.join(cache_dir, filename)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filename = f"{today}_{h}.json"
    return os.path.join(cache_dir, filename)


def _read_fresh_cache(cache_path: str, cache_ttl: float) -> Optional[bytes]:
    """Return the cached body if the entry is younger than cache_ttl seconds.

    An entry without a numeric fetched_at (written before the TTL existed)
    counts as expired, and so does one stamped in the future.
    """
    with open(cache_path, "r", encoding="utf-8") as f:
        cache_data = json.load(f)
    fetched_at = cache_data.get("fetched_at")
    if not isinstance(fetched_at, (int, float)):
        return None
    age = datetime.now(timezone.utc).timestamp() - fetched_at
    if age < 0 or age >= cache_ttl:
        return None
    return base64.b64decode(cache_data["content"].encode('utf-8'))


def fetch_url_with_retry(
    url: str,
    headers: dict = None,
    timeout: int = 10,
    retries: int = 3,
    backoff_factor: float = 1.5,
    use_cache: bool = True,
    provider: str = None,
    cache_ttl: float = DEFAULT_CACHE_TTL,
) -> bytes:
    """
    Fetches the content of a URL with retry logic for transient errors.
    Handles timeouts, connection errors, and SSL handshake/EOF violations.
    Caches successful responses locally when use_cache is True and serves
    them for cache_ttl seconds; pass use_cache=False for live data.
    Enforces global rate limits if provider is specified.
    Log lines carry the URL with API keys masked.
    """
    if headers is None:
        headers = {'User-Agent': 'Mozilla/5.0'}
    safe_url = redact_secrets(url)

    # Check cache first (cached hits do not consume API quota)
    if use_cache:
        cache_path = _get_cache_path(url, headers)
        if os.path.exists(cache_path):
            try:
                cached = _read_fresh_cache(cache_path, cache_ttl)
            except Exception as cache_err:
                print(f"Warning: Failed to read cache file {cache_path}: {cache_err}. Proceeding with live request.")
                cached = None
            if cached is not None:
                return cached

    # Check rate limiter before making live external call
    if provider:
        from backend.services.rate_limiter import rate_limiter
        if not rate_limiter.try_call(provider):
            raise RuntimeError(f"Rate limit safeguard triggered for '{provider}'. External network call blocked.")

    req = urllib.request.Request(url, headers=headers)
    context = ssl.create_default_context()
    
    last_error = None
    delay = 1.0
    
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=context) as response:
                content = response.read()
                
                # Write to cache if request was successful
                if use_cache:
                    try:
                        cache_path = _get_cache_path(url, headers)
                        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                        # No URL or headers: they carry API keys and tokens.
                        cache_data = {
                            "fetched_at": datetime.now(timezone.utc).timestamp(),
                            "content": base64.b64encode(content).decode('utf-8')
                        }
                        with open(cache_path, "w", encoding="utf-8") as f:
                            json.dump(cache_data, f)
                    except Exception as cache_write_err:
                        print(f"Warning: Failed to write to cache file: {cache_write_err}")
                        
                return content
        except urllib.error.HTTPError as e:
            # Retry on 5xx server errors or 429 Too Many Requests
            if e.code in (429, 500, 502, 503, 504):
                last_error = e
                wait_time = 30.0 if e.code == 429 else delay
                print(f"HTTP error {e.code} fetching {safe_url} (attempt {attempt}/{retries}). Retrying in {wait_time}s...")
                if attempt < retries:
                    time.sleep(wait_time)
                    delay *= backoff_factor
                continue
            else:
                # Fail immediately for other 4xx errors (e.g. 404, 403, 400)
                print(f"HTTP error {e.code} fetching {safe_url}. Failing immediately.")
                raise e
        except (urllib.error.URLError, ConnectionError, TimeoutError, ssl.SSLError) as e:
            last_error = e
            print(f"Network/SSL error fetching {safe_url}: {redact_secrets(e)} (attempt {attempt}/{retries}). Retrying in {delay}s...")
        
        if attempt < retries:
            time.sleep(delay)
            delay *= backoff_factor
            
    print(f"Failed to fetch {safe_url} after {retries} attempts. Last error: {redact_secrets(last_error)}")
    raise last_error

def fetch_json_with_retry(
    url: str,
    headers: dict = None,
    timeout: int = 10,
    retries: int = 3,
    backoff_factor: float = 1.5,
    use_cache: bool = True,
    provider: str = None,
    raise_on_rate_limit: bool = False,
    cache_ttl: float = DEFAULT_CACHE_TTL,
) -> Any:
    """Fetches a URL and parses it as JSON."""
    try:
        content = fetch_url_with_retry(
            url,
            headers=headers,
            timeout=timeout,
            retries=retries,
            backoff_factor=backoff_factor,
            use_cache=use_cache,
            provider=provider,
            cache_ttl=cache_ttl,
        )
        return json.loads(content.decode('utf-8'))
    except RuntimeError as r_err:
        print(redact_secrets(r_err))
        if raise_on_rate_limit:
            raise
        return {}

fetch_json = fetch_json_with_retry

