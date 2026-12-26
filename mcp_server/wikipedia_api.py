"""Wikipedia API utilities for the MCP server."""

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from contextvars import ContextVar

WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"  # default / enwiki shortcut
PETSCAN_URL = "https://petscan.wmcloud.org/"
USER_AGENT = "WikipediaTopicBuilder/1.0 (https://topic-builder.wikiedu.org/; sage@wikiedu.org)"
REQUEST_DELAY = 0.05


def wiki_api_url(wiki='en'):
    """Build the api.php URL for a given Wikipedia language edition.
    Wikipedia has 300+ language codes; we don't validate here — an unknown
    code will surface as an HTTP/DNS error at request time."""
    return f"https://{wiki}.wikipedia.org/w/api.php"

_last_request_time = 0

# Rate limit tracking (process-cumulative)
_rate_limit_hits = 0
_last_rate_limit_time = None

# Per-call counters. A tool resets these at entry, and log_usage reads them
# at exit to attribute cost (api_calls + rate-limit events) to that specific
# tool invocation. ContextVars are propagated through async call chains by
# default, so concurrent MCP sessions don't clobber each other.
_call_api_calls: ContextVar[int] = ContextVar('_call_api_calls', default=0)
_call_rate_limit_hits: ContextVar[int] = ContextVar('_call_rate_limit_hits', default=0)

logger = logging.getLogger("wikipedia_api")


def reset_call_counters():
    """Zero out per-call counters. Call at the start of each tool invocation."""
    _call_api_calls.set(0)
    _call_rate_limit_hits.set(0)


def get_call_counters() -> dict:
    """Read per-call counters. Call at the end of a tool invocation."""
    return {
        'wikipedia_api_calls': _call_api_calls.get(),
        'rate_limit_hits_this_call': _call_rate_limit_hits.get(),
    }


def get_rate_limit_stats():
    """Return rate limit stats for monitoring."""
    return {
        'total_rate_limit_hits': _rate_limit_hits,
        'last_rate_limit_time': _last_rate_limit_time,
    }


def api_get(url, params=None, timeout=30, post_body=None):
    """HTTP call routed through this module's rate-limiter + counters.

    `post_body` (optional): if provided, send as POST with
    application/x-www-form-urlencoded body. Used for large SPARQL VALUES
    clauses that overflow a GET URL. When set, `params` is ignored and
    `post_body` must be a urlencoded bytes string.
    """
    global _last_request_time, _rate_limit_hits, _last_rate_limit_time
    elapsed = time.time() - _last_request_time
    if elapsed < REQUEST_DELAY:
        time.sleep(REQUEST_DELAY - elapsed)

    if post_body is not None:
        full_url = url
    elif params:
        query_string = urllib.parse.urlencode(params, doseq=True)
        full_url = f"{url}?{query_string}"
    else:
        full_url = url

    req = urllib.request.Request(full_url, data=post_body)
    req.add_header('User-Agent', USER_AGENT)
    if post_body is not None:
        req.add_header('Content-Type', 'application/x-www-form-urlencoded')

    for attempt in range(3):
        try:
            _last_request_time = time.time()
            _call_api_calls.set(_call_api_calls.get() + 1)
            with urllib.request.urlopen(req, timeout=timeout) as response:
                # Check for rate limit warning headers
                retry_after = response.headers.get('Retry-After')
                if retry_after:
                    _rate_limit_hits += 1
                    _call_rate_limit_hits.set(_call_rate_limit_hits.get() + 1)
                    _last_rate_limit_time = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                    wait = int(retry_after)
                    logger.warning(f"Rate limited (Retry-After: {wait}s). Total hits: {_rate_limit_hits}")
                    time.sleep(wait)

                return json.loads(response.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                _rate_limit_hits += 1
                _call_rate_limit_hits.set(_call_rate_limit_hits.get() + 1)
                _last_rate_limit_time = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                retry_after = e.headers.get('Retry-After', (attempt + 1) * 5)
                wait = int(retry_after)
                logger.warning(f"HTTP 429 rate limited, waiting {wait}s. Total hits: {_rate_limit_hits}")
                time.sleep(wait)
                continue
            elif e.code >= 500:
                wait = (attempt + 1) * 2
                logger.warning(f"HTTP {e.code}, retrying in {wait}s")
                time.sleep(wait)
                continue
            raise
        except urllib.error.URLError as e:
            if attempt < 2:
                wait = (attempt + 1) * 2
                logger.warning(f"URL error: {e.reason}, retrying in {wait}s")
                time.sleep(wait)
                continue
            raise


def api_query(params, wiki='en'):
    params = dict(params)
    params['action'] = 'query'
    params['format'] = 'json'
    params['formatversion'] = '2'
    params['maxlag'] = '5'  # back off if MediaWiki servers are lagged >5s
    return api_get(wiki_api_url(wiki), params)


def petscan_query(params: dict, timeout: int = 60) -> tuple[list[dict], dict]:
    """Run a PetScan compound query. Returns (rows, meta).

    PetScan (https://petscan.wmcloud.org/) is a Wikimedia Cloud Services
    tool that performs compound category/template/sitelinks/SPARQL queries
    in a single HTTP call. One round-trip regardless of query complexity.

    `params` is a dict of PetScan URL parameters (see the petscan() MCP
    tool's docstring for the parameter menu). `format=json` and `doit=1`
    are added automatically.

    Each row in the returned list has at minimum:
      - `title`: page title (with underscores; normalize before use)
      - `id`: page ID
      - `len`: byte length
      - `namespace`: numeric namespace ID
      - `nstext`: namespace name
      - `metadata.wikidata`: QID when present (often blank for non-articles)
      - `touched`: last-touched timestamp YYYYMMDDHHMMSS

    `meta` carries the query echo + querytime_sec from PetScan's response
    envelope, useful for diagnostics.

    Reuses `api_get` so PetScan calls inherit User-Agent, rate-limit
    backoff, and per-call counters. Each PetScan call counts as one
    `wikipedia_api_calls` entry — fair from a network-cost POV even
    though one PetScan call substitutes for many MediaWiki round-trips.
    """
    qp = dict(params)
    qp.setdefault('format', 'json')
    qp.setdefault('doit', '1')
    data = api_get(PETSCAN_URL, qp, timeout=timeout)
    if not isinstance(data, dict):
        return [], {}
    # PetScan envelope: {"*": [{"a": {"*": [<rows>], "type": "..."}, "n": "..."}], ...}
    rows: list[dict] = []
    meta: dict = {}
    outer_list = data.get('*', [])
    if isinstance(outer_list, list) and outer_list:
        first = outer_list[0]
        if isinstance(first, dict):
            inner = first.get('a', {})
            if isinstance(inner, dict):
                rows_raw = inner.get('*', [])
                if isinstance(rows_raw, list):
                    rows = rows_raw
    inner_meta = data.get('a', {})
    if isinstance(inner_meta, dict):
        meta = {
            'query_echo': inner_meta.get('query', {}),
            'querytime_sec': inner_meta.get('querytime_sec'),
        }
    return rows, meta


def api_query_all(params, result_key, max_items=50000, wiki='en'):
    params = dict(params)
    params['action'] = 'query'
    params['format'] = 'json'
    params['formatversion'] = '2'
    url = wiki_api_url(wiki)
    count = 0
    while True:
        data = api_get(url, params)
        if 'query' in data and result_key in data['query']:
            for item in data['query'][result_key]:
                yield item
                count += 1
                if count >= max_items:
                    return
        if 'continue' in data:
            params.update(data['continue'])
        else:
            break


def normalize_title(title):
    title = urllib.parse.unquote(title)
    title = title.replace('_', ' ')
    if title:
        title = title[0].upper() + title[1:]
    return title.strip()


def _first_sentence(text, max_chars=200):
    """Extract a best-effort first sentence from a plain-text REST extract.
    Recognizes ASCII `.!?` followed by whitespace/eos AND full-width CJK
    sentence-enders `。！？` (no whitespace needed — CJK doesn't space
    between sentences). Skips any match within the first 30 chars (likely
    an abbreviation like 'Dr.' / 'Mt.') and caps at max_chars so long
    opening sentences don't bloat the description column."""
    if not text:
        return ''
    text = text.strip()
    import re
    match = re.search(r'(?:[.!?](?:\s|$)|[。！？])', text[30:])
    if match:
        end = 30 + match.end()
        result = text[:end]
        if len(result) > max_chars:
            return result[:max_chars].rstrip() + '…'
        return result
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + '…'
    return text


def fetch_rest_intros(titles, wiki, deadline=None):
    """Fetch first-sentence intros from MediaWiki's REST page-summary
    endpoint. Returns `(out, unprobed)` — a dict of title -> first
    sentence (may be empty string when the page is missing or the
    extract is blank) plus a list of titles that were NOT probed
    because the monotonic `deadline` was exhausted mid-loop.

    Per-call cost is one HTTP round-trip, so a sequential loop over
    N empty titles takes ~N × p99 latency. On large topics with many
    empty Wikidata short-descs (e.g. transliterated geography, older
    biographies) this can push a tool past its client transport's
    timeout — pass a `deadline` to bail early and let the caller
    retry the unprobed titles on the next invocation.

    Intended as a fallback when Wikidata short-descs are empty."""
    import urllib.parse
    out = {}
    unprobed = []
    base = f"https://{wiki}.wikipedia.org/api/rest_v1/page/summary/"
    for title in titles:
        if deadline is not None and time.monotonic() >= deadline:
            unprobed.append(title)
            continue
        encoded = urllib.parse.quote(title.replace(' ', '_'), safe='')
        try:
            data = api_get(base + encoded, timeout=10)
        except Exception:
            out[title] = ''
            continue
        extract = (data or {}).get('extract', '') if isinstance(data, dict) else ''
        out[title] = _first_sentence(extract) if extract else ''
    return out, unprobed


def fetch_descriptions_with_fallback(titles, wiki='en', deadline=None):
    """Fetch Wikidata short-descs, then fall back to REST /page/summary
    intros for titles where Wikidata came back empty. Returns dict
    title -> description.

    Earlier versions skipped the REST fallback on enwiki on the
    assumption Wikidata shortdescs are near-complete there. In practice
    older-era biography articles commonly have no shortdesc set,
    leaving ~20% blank in topics like Pulitzer IR. The REST extract
    hits a distinct endpoint per title, so a large batch of empties
    can blow past a client transport timeout — pass `deadline` (a
    `time.monotonic()` cutoff) to bail early. Titles that weren't
    probed are OMITTED from the returned dict so the caller's DB write
    doesn't lock them in as permanently empty; a follow-up call will
    retry them."""
    out = fetch_short_descriptions(titles, wiki=wiki, deadline=deadline)
    empty_titles = [t for t, d in out.items() if not d]
    if not empty_titles:
        return out
    rest, unprobed = fetch_rest_intros(empty_titles, wiki, deadline=deadline)
    for t, intro in rest.items():
        if intro:
            out[t] = intro
    # Don't persist the Wikidata-empty verdict for titles we couldn't
    # probe the REST endpoint for — drop them from the dict so the DB
    # layer leaves them NULL (still-undescribed) and a retry actually
    # re-attempts them.
    for t in unprobed:
        out.pop(t, None)
    return out


def resolve_redirects(titles, wiki='en', deadline=None):
    """Batched redirect + normalization resolver against MediaWiki.

    Returns a tuple (redirect_map, missing_titles, complete) where:
      - redirect_map: dict of `from → to` covering both redirects and
        normalizations. Chains aren't pre-flattened; caller follows them
        iteratively (cap depth to prevent cycles).
      - missing_titles: set of titles MediaWiki reports as non-existent
        after normalization/redirects. These are dead links — no article
        exists under that title or any redirect chain from it.
      - complete: False if the caller-provided deadline was hit before
        all batches finished. On incomplete, the partial map / set are
        still returned but the caller should decide whether to apply them
        (usually not, since a partial map yields inconsistent state).

    `deadline` is a `time.monotonic()` cutoff; pass None for no budget.
    Batches at 50 titles per call; rate-limited by the shared `api_get`.
    """
    redirect_map = {}
    missing = set()
    complete = True
    for i in range(0, len(titles), 50):
        if deadline is not None and time.monotonic() >= deadline:
            complete = False
            break
        batch = titles[i:i + 50]
        params = {'titles': '|'.join(batch), 'redirects': '1'}
        data = api_query(params, wiki=wiki)
        query = data.get('query', {}) if isinstance(data, dict) else {}
        for r in query.get('redirects', []):
            redirect_map[r['from']] = r['to']
        for n in query.get('normalized', []):
            redirect_map[n['from']] = n['to']
        for p in query.get('pages', []):
            if p.get('missing', False):
                missing.add(p.get('title', ''))
    return redirect_map, missing, complete


def apply_redirect_map(titles, redirect_map, max_depth=5):
    """Follow the redirect chain for each title up to `max_depth`.
    Returns dict title → canonical_title.
    """
    out = {}
    for title in titles:
        target = title
        for _ in range(max_depth):
            if target in redirect_map:
                target = redirect_map[target]
            else:
                break
        out[title] = target
    return out


def fetch_article_leads(titles, wiki='en', sentences=3):
    """Fetch the lead (first N sentences of the article body) for each title
    via MediaWiki's `prop=extracts&exintro=1&exsentences=N&explaintext=1`.

    Returns dict title -> lead text (empty string if the page is missing or
    the extract comes back blank). Unlike `fetch_short_descriptions`
    (Wikidata pageprops) or `fetch_rest_intros` (REST summary, one-round-
    trip per title), this hits the action API with `exlimit=20` and
    follows normalizations + redirects so the caller's title casing /
    underscore quirks map to the canonical page. Use for disambiguating
    ambiguous shortdescs, where the Wikidata one-liner lies about the
    subject's notability (e.g. "American academic" for an applied-STEM
    researcher, "American long jumper" for someone who is also a plasma
    physicist). `sentences` is capped at 5.
    """
    sentences = max(1, min(5, int(sentences)))
    out = {t: '' for t in titles}
    for i in range(0, len(titles), 20):
        batch = titles[i:i + 20]
        data = api_query({
            'titles': '|'.join(batch),
            'prop': 'extracts',
            'exintro': '1',
            'explaintext': '1',
            'exsentences': str(sentences),
            'exlimit': '20',
            'redirects': '1',
        }, wiki=wiki)
        query = data.get('query', {}) if isinstance(data, dict) else {}
        chain = {t: t for t in batch}
        for item in query.get('normalized', []):
            for k, v in list(chain.items()):
                if v == item.get('from'):
                    chain[k] = item.get('to')
        for item in query.get('redirects', []):
            for k, v in list(chain.items()):
                if v == item.get('from'):
                    chain[k] = item.get('to')
        extracts = {}
        for page in query.get('pages', []):
            if page.get('missing'):
                continue
            title = page.get('title')
            extract = page.get('extract', '') or ''
            if title:
                extracts[title] = extract.strip()
        for orig, target in chain.items():
            if extracts.get(target):
                out[orig] = extracts[target]
    return out


# ── Wikidata SPARQL ────────────────────────────────────────────────────────
#
# query.wikidata.org has stricter rate limits than the per-wiki action API:
# a 60s per-query hard cap, 5 req/s soft throttle, and a strict User-Agent
# requirement. An in-memory TTL cache avoids re-hitting the endpoint for
# repeated helper calls inside a session. The cache is process-local — it
# resets on deploys, which is fine: miss cost is one query, not catastrophic.

WIKIDATA_SPARQL_ENDPOINT = "https://query.wikidata.org/sparql"
_wikidata_cache: dict[str, tuple[float, list[dict]]] = {}
_WIKIDATA_CACHE_TTL_S = 3600  # 1 hour


def _simplify_sparql_binding(binding: dict) -> dict:
    """Flatten a SPARQL binding row to {var_name: value_str}.

    Wikidata returns bindings as {var: {type, value, ...}}. We drop the
    type metadata and simplify entity URIs to bare QIDs — the AI cares
    about `Q25308`, not `http://www.wikidata.org/entity/Q25308`. Same
    for property URIs (`P171` vs the full URI). Literal values pass
    through untouched."""
    row = {}
    for var, cell in binding.items():
        val = cell.get('value', '')
        if cell.get('type') == 'uri':
            if val.startswith('http://www.wikidata.org/entity/'):
                val = val[len('http://www.wikidata.org/entity/'):]
            elif val.startswith('http://www.wikidata.org/prop/'):
                # Property URIs come in several flavors; last segment is the PID.
                val = val.rsplit('/', 1)[-1]
        row[var] = val
    return row


def wikidata_sparql(query: str, timeout: int = 60,
                   use_cache: bool = True,
                   method: str = 'GET') -> list[dict]:
    """Run a SPARQL query against query.wikidata.org.

    Returns a list of simplified binding dicts — each dict maps SELECT
    variable name to string value, with entity URIs reduced to bare QIDs.
    Reuses `api_get`, so per-call counters + rate-limit backoff + User-Agent
    handling come for free.

    `use_cache=True` (default) hits an in-memory 1-hour TTL cache keyed
    by the query text. Pass False for diagnostics or when you know data
    has changed.

    `method='POST'` sends the query in the request body — required for
    large VALUES clauses that would overflow a GET URL (practical limit
    ~6KB on the GET path). Use POST when you know the query is large
    (e.g. VALUES of hundreds of QIDs); GET is fine for typical queries
    and gets logged in WDQS's query log for diagnostics."""
    import hashlib
    cache_key = hashlib.sha256(query.encode('utf-8')).hexdigest()
    if use_cache:
        cached = _wikidata_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < _WIKIDATA_CACHE_TTL_S:
            return cached[1]

    if method == 'POST':
        body = urllib.parse.urlencode(
            {'query': query, 'format': 'json'}).encode('utf-8')
        data = api_get(WIKIDATA_SPARQL_ENDPOINT, post_body=body,
                       timeout=timeout)
    else:
        params = {'query': query, 'format': 'json'}
        data = api_get(WIKIDATA_SPARQL_ENDPOINT, params, timeout=timeout)
    if not isinstance(data, dict):
        return []
    bindings = (data.get('results', {}) or {}).get('bindings', []) or []
    rows = [_simplify_sparql_binding(b) for b in bindings]

    if use_cache:
        _wikidata_cache[cache_key] = (time.monotonic(), rows)
    return rows


WIKIDATA_API = "https://www.wikidata.org/w/api.php"


def wikidata_search_entity(term: str, language: str = 'en',
                           entity_type: str = 'item',
                           limit: int = 10) -> list[dict]:
    """Label-search Wikidata for candidate entities (or properties) matching
    `term`. The first stop before `wikidata_entities_by_property` — the AI
    often doesn't know the exact QID for a concept, and guessing is worse
    than searching (Q27868 looks like it should be Bulbophyllum but is
    actually the Eacles moth genus).

    Returns a list of up to `limit` candidates, each with `qid`, `label`,
    `description`, and any `aliases`. Uses Wikidata's wbsearchentities
    action — far cheaper than a label-matching SPARQL query (one API call,
    ~100ms).

    `entity_type` is "item" (default; returns Q-IDs) or "property"
    (returns P-IDs — useful for finding properties by name:
    `wikidata_search_entity("parent taxon", entity_type="property")`).

    `language` is the search language. Falls back to English match text
    if the term has no match in the requested language."""
    if entity_type not in ('item', 'property'):
        raise ValueError("entity_type must be 'item' or 'property'")
    params = {
        'action': 'wbsearchentities',
        'search': term,
        'language': language,
        'type': entity_type,
        'format': 'json',
        'formatversion': '2',
        'limit': str(max(1, min(int(limit), 50))),
    }
    data = api_get(WIKIDATA_API, params)
    if not isinstance(data, dict):
        return []
    out = []
    for item in data.get('search', []) or []:
        out.append({
            'qid': item.get('id', ''),
            'label': item.get('label', ''),
            'description': item.get('description', ''),
            'aliases': item.get('aliases', []) or [],
            'match_type': (item.get('match') or {}).get('type', ''),
            'match_text': (item.get('match') or {}).get('text', ''),
        })
    return out


def wikidata_entities_by_property(property_id: str, value_qid: str,
                                  wiki: str = 'en',
                                  limit: int = 500) -> list[dict]:
    """Common-case helper: find Wikidata entities whose `property_id` links
    to `value_qid`, returning QID + label + per-wiki sitelink title +
    description.

    Both arguments are bare IDs — `"P171"` (parent taxon) + `"Q25308"`
    (Orchidaceae) returns every entity whose parent taxon is Orchidaceae.
    Result row shape:
        {"qid": "Q...",
         "label": "...",           # label in `wiki`'s language
         "title": "...",           # sitelink title on <wiki>.wikipedia.org,
                                   # empty if no sitelink exists
         "description": "..."}     # Wikidata description, empty if none

    Titles come with underscores replaced by spaces so they match the
    working-list format.

    Use this when you want "give me all the X whose Y is Z." For
    compound queries or anything with multiple properties, drop down
    to raw `wikidata_sparql`."""
    # Be conservative: accept Q-id values only. Literal-valued properties
    # like P50 (author) can still go through raw SPARQL — document in the
    # MCP tool layer.
    if not property_id.startswith('P') or not value_qid.startswith('Q'):
        raise ValueError(
            "property_id must start with 'P' (e.g. 'P171') and value_qid "
            "must start with 'Q' (e.g. 'Q25308'). For literal-valued "
            "queries, use wikidata_sparql directly."
        )
    limit = max(1, min(int(limit), 10000))
    sparql = f"""
    SELECT ?item ?itemLabel ?article ?description ?sitelinkCount WHERE {{
      ?item wdt:{property_id} wd:{value_qid} .
      OPTIONAL {{
        ?article schema:about ?item ;
                 schema:isPartOf <https://{wiki}.wikipedia.org/> .
      }}
      OPTIONAL {{
        ?item schema:description ?description .
        FILTER(LANG(?description) = "{wiki}")
      }}
      OPTIONAL {{ ?item wikibase:sitelinks ?sitelinkCount . }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{wiki}". }}
    }}
    LIMIT {limit}
    """
    rows = wikidata_sparql(sparql)
    title_prefix = f"https://{wiki}.wikipedia.org/wiki/"
    out = []
    for r in rows:
        article_url = r.get('article', '')
        title = ''
        if article_url.startswith(title_prefix):
            title = urllib.parse.unquote(
                article_url[len(title_prefix):]).replace('_', ' ')
        # sitelinkCount comes back as a string; coerce to int. An entity
        # with no sitelinks at all (genuine not-on-any-wiki) is distinct
        # from one with sitelinks on other wikis but not the requested
        # one (translation / merge-target candidate).
        try:
            sitelink_count = int(r.get('sitelinkCount', '') or 0)
        except (TypeError, ValueError):
            sitelink_count = 0
        out.append({
            'qid': r.get('item', ''),
            'label': r.get('itemLabel', ''),
            'title': title,
            'description': r.get('description', ''),
            'has_sitelink_on_wiki': bool(title),
            'sitelink_count': sitelink_count,
        })
    return out


def wikidata_entities_by_property_titles_only(
        property_id: str, value_qid: str, wiki: str = 'en',
        limit: int = 500) -> list[dict]:
    """Like `wikidata_entities_by_property` but returns only
    `{qid, title, sitelink_count}` per row — no label, no description.
    Use when paging through hundreds of well-attested entities where
    the entity body would overflow the MCP transport cap. Sorted by
    sitelink_count descending so the most-cited entities surface first.
    """
    if not property_id.startswith('P') or not value_qid.startswith('Q'):
        raise ValueError(
            "property_id must start with 'P' (e.g. 'P171') and value_qid "
            "must start with 'Q' (e.g. 'Q25308'). For literal-valued "
            "queries, use wikidata_sparql directly."
        )
    limit = max(1, min(int(limit), 10000))
    sparql = f"""
    SELECT ?item ?article ?sitelinkCount WHERE {{
      ?item wdt:{property_id} wd:{value_qid} .
      OPTIONAL {{
        ?article schema:about ?item ;
                 schema:isPartOf <https://{wiki}.wikipedia.org/> .
      }}
      OPTIONAL {{ ?item wikibase:sitelinks ?sitelinkCount . }}
    }}
    ORDER BY DESC(?sitelinkCount)
    LIMIT {limit}
    """
    rows = wikidata_sparql(sparql)
    title_prefix = f"https://{wiki}.wikipedia.org/wiki/"
    out = []
    for r in rows:
        article_url = r.get('article', '')
        title = ''
        if article_url.startswith(title_prefix):
            title = urllib.parse.unquote(
                article_url[len(title_prefix):]).replace('_', ' ')
        try:
            sitelink_count = int(r.get('sitelinkCount', '') or 0)
        except (TypeError, ValueError):
            sitelink_count = 0
        out.append({
            'qid': r.get('item', ''),
            'title': title,
            'sitelink_count': sitelink_count,
        })
    return out


# Wikidata P31 (instance of) values → narrow type bucket. Bucketing is
# deliberately small: the goal is to surface "X-shaped row in a list of
# Y" patterns (a person tagged in a taxonomy list, a taxon in a bio
# list), not to give an authoritative ontology. Anything not in the map
# is `other`; titles with no Wikidata QID OR no P31 are `unknown`.
_P31_TYPE_BUCKETS: dict[str, str] = {
    # person
    "Q5": "person",
    # taxon — covers plants, animals, fungi
    "Q16521": "taxon",
    "Q713623": "taxon",      # clade
    # place
    "Q486972": "place",      # human settlement
    "Q3624078": "place",     # sovereign state
    "Q6256": "place",        # country
    "Q15642541": "place",    # historical-administrative entity
    "Q56061": "place",       # administrative territorial entity
    "Q23397": "place",       # lake
    "Q4022": "place",        # river
    "Q8502": "place",        # mountain
    "Q35657": "place",       # state of the United States
    # organization
    "Q43229": "organization",
    "Q4830453": "organization",   # business
    "Q31855": "organization",     # research institute
    "Q3918": "organization",      # university
    "Q875538": "organization",    # public university
    "Q163740": "organization",    # nonprofit organization
    # work
    "Q571": "work",          # book
    "Q11424": "work",        # film
    "Q2865907": "work",      # literary work
    "Q7725634": "work",      # literary work (broader)
    "Q5398426": "work",      # television series
    "Q482994": "work",       # album
    "Q7366": "work",         # song
    "Q386724": "work",       # work
    # concept / abstract
    "Q11862829": "concept",  # academic discipline
    "Q2996394": "concept",   # biological process
    "Q151885": "concept",    # concept
    "Q1914636": "concept",   # activity
    # meta — disambiguation pages, list articles, etc. Worth tagging
    # because a list-page harvest will sometimes pick up these
    # accidentally and the AI wants to spot them.
    "Q4167410": "meta",      # Wikimedia disambiguation page
    "Q4167836": "meta",      # Wikimedia category
    "Q13406463": "meta",     # Wikimedia list article
    "Q11266439": "meta",     # Wikimedia template
}


def annotate_types_for_titles(titles, wiki: str = 'en') -> dict:
    """Resolve a list of Wikipedia titles to narrow type buckets via
    Wikidata, in two batched API calls regardless of how many titles
    are passed.

    Returns:
        {
          "annotations": {title: {"qid": "Q...", "p31": "Q...",
                                  "inferred_type": "person|taxon|place|"
                                                    "organization|work|"
                                                    "concept|meta|other|"
                                                    "unknown"}},
          "summary": {bucket: count for bucket in <observed buckets>},
        }

    Cost: O(1) round trips to Wikidata regardless of len(titles), modulo
    batching constraints. `fetch_wikidata_qids` paginates the langlinks
    API in chunks (already shipped). The P31 resolution is one SPARQL
    `VALUES` query covering all resolved QIDs — chunked at 500 QIDs per
    query if you have more.

    `unknown` covers two distinct cases that downstream callers should
    treat as equivalent: title has no Wikidata QID at all (no Wikipedia
    article, or article exists but is unsynced), and title has a QID
    but no P31 statement. Either way the type is unknown — never
    silently coerced to a positive bucket.
    """
    if not titles:
        return {"annotations": {}, "summary": {}}

    qid_map = fetch_wikidata_qids(titles, wiki=wiki)
    qids = [q for q in qid_map.values() if q]
    p31_by_qid: dict[str, str] = {}

    chunk_size = 500
    for i in range(0, len(qids), chunk_size):
        chunk = qids[i:i + chunk_size]
        values_clause = " ".join(f"wd:{q}" for q in chunk)
        sparql = f"""
        SELECT ?item ?p31 WHERE {{
          VALUES ?item {{ {values_clause} }}
          OPTIONAL {{ ?item wdt:P31 ?p31 . }}
        }}
        """
        try:
            rows = wikidata_sparql(sparql)
        except Exception:
            # If a chunk fails (rare — usually a transient WDQS issue),
            # skip it: rows in this chunk fall through to "unknown".
            # Better than failing the whole annotation pass.
            continue
        for r in rows:
            qid = r.get('item', '')
            p31 = r.get('p31', '')
            if not qid or not p31:
                continue
            # Keep the first P31 seen — entities can have multiple,
            # but the first one in result order is usually the most
            # canonical.
            p31_by_qid.setdefault(qid, p31)

    annotations: dict[str, dict] = {}
    summary: dict[str, int] = {}
    for title in titles:
        qid = qid_map.get(title, '') or ''
        p31 = p31_by_qid.get(qid, '') if qid else ''
        if not qid or not p31:
            bucket = "unknown"
        else:
            bucket = _P31_TYPE_BUCKETS.get(p31, "other")
        annotations[title] = {
            "qid": qid,
            "p31": p31,
            "inferred_type": bucket,
        }
        summary[bucket] = summary.get(bucket, 0) + 1
    return {"annotations": annotations, "summary": summary}


def fetch_wikidata_qids(titles, wiki='en'):
    """Resolve Wikipedia article titles to Wikidata QIDs via the
    pageprops API (wikibase_item). Returns a dict mapping each input
    title to its QID (or empty string when the page has no QID —
    redirects, disambig pages, brand-new articles). Batched 50 titles
    per call; follows title normalizations + redirects so the stored
    working-list title matches even if it's a slight variant of the
    canonical page title. Cheap: 1 api.php call per 50 titles."""
    out = {t: '' for t in titles}
    if not titles:
        return out
    for i in range(0, len(titles), 50):
        batch = titles[i:i + 50]
        data = api_query({
            'titles': '|'.join(batch),
            'prop': 'pageprops',
            'ppprop': 'wikibase_item',
            'redirects': '1',
        }, wiki=wiki)
        query = data.get('query', {}) if isinstance(data, dict) else {}
        # Chain normalizations and redirects: original -> canonical title.
        chain = {t: t for t in batch}
        for item in query.get('normalized', []):
            for k, v in list(chain.items()):
                if v == item.get('from'):
                    chain[k] = item.get('to')
        for item in query.get('redirects', []):
            for k, v in list(chain.items()):
                if v == item.get('from'):
                    chain[k] = item.get('to')
        qids = {}
        for page in query.get('pages', []):
            title = page.get('title')
            qid = (page.get('pageprops') or {}).get('wikibase_item', '')
            if title:
                qids[title] = qid
        for orig, target in chain.items():
            if target in qids:
                out[orig] = qids[target]
    return out


# ── Wikipedia description helpers ─────────────────────────────────────────


def fetch_short_descriptions(titles, wiki='en', deadline=None):
    """Fetch Wikidata short descriptions for a list of article titles.

    Returns a dict mapping each input title to its short description (empty
    string if missing). Uses the pageprops API in batches of 50 and follows
    title normalizations + redirects so titles stored in slightly different
    form still get matched to the canonical page. `wiki` selects the
    language edition (e.g. 'en', 'de', 'es'). Omit batches not started
    before the monotonic deadline so callers can retry those titles.
    """
    out = {}
    for i in range(0, len(titles), 50):
        if deadline is not None and time.monotonic() >= deadline:
            break
        batch = titles[i:i + 50]
        data = api_query({
            'titles': '|'.join(batch),
            'prop': 'pageprops',
            'ppprop': 'wikibase-shortdesc',
            'redirects': '1',
        }, wiki=wiki)
        query = data.get('query', {}) if isinstance(data, dict) else {}
        # Chain normalizations and redirects: original -> canonical page title.
        chain = {t: t for t in batch}
        for item in query.get('normalized', []):
            for k, v in list(chain.items()):
                if v == item.get('from'):
                    chain[k] = item.get('to')
        for item in query.get('redirects', []):
            for k, v in list(chain.items()):
                if v == item.get('from'):
                    chain[k] = item.get('to')
        descs = {}
        for page in query.get('pages', []):
            title = page.get('title')
            desc = (page.get('pageprops') or {}).get('wikibase-shortdesc', '')
            if title:
                descs[title] = desc
        for orig, target in chain.items():
            out[orig] = descs.get(target) or ''
    return out
