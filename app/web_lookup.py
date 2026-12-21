"""
Best-effort web lookup for client/brand names during clarification.

Providers are free and keyless: DuckDuckGo Instant Answer API and Wikidata
``wbsearchentities``. A paid provider (Yandex Search API, …) can later be
added behind the same interface without touching the callers.

Options live in the «Уточнение» rules (``app/refine/rules.py``):
``web_lookup_enabled``, ``web_lookup_duckduckgo``, ``web_lookup_wikidata``,
``web_lookup_max_results``.

The lookup is advisory only: a network or JSON error from one provider just
drops that provider's results. Nothing here writes to the database.
"""

from __future__ import annotations

import json
from urllib.parse import urlencode
from urllib.request import Request, urlopen

USER_AGENT = "AlbionPhotoBase/1.0 (web lookup)"
DEFAULT_TIMEOUT = 10.0
MAX_RESULTS = 20


def _fetch_json(url: str, timeout: float) -> dict:
    request = Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )

    # Fixed provider URLs only (https); no user-controlled host.
    with urlopen(request, timeout=timeout) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def _options() -> dict:
    """Current options from the «Уточнение» rules, with safe defaults."""

    from app.refine.rules import get_rules

    rules = get_rules().get("rules") or {}

    return {
        "enabled": bool(rules.get("web_lookup_enabled", True)),
        "duckduckgo": bool(rules.get("web_lookup_duckduckgo", True)),
        "wikidata": bool(rules.get("web_lookup_wikidata", True)),
        "max_results": int(rules.get("web_lookup_max_results", 5)),
    }


def _ddg_topics(entries) -> list[dict]:
    """Flatten RelatedTopics: entries are either a topic or a named group."""

    topics: list[dict] = []

    for entry in entries or []:
        if not isinstance(entry, dict):
            continue

        if "Topics" in entry:
            topics.extend(_ddg_topics(entry.get("Topics")))
        else:
            topics.append(entry)

    return topics


def _duckduckgo(term: str, *, limit: int, timeout: float) -> list[dict]:
    url = "https://api.duckduckgo.com/?" + urlencode(
        {
            "q": term,
            "format": "json",
            "no_html": "1",
            "skip_disambig": "1",
        }
    )
    data = _fetch_json(url, timeout)
    items: list[dict] = []

    abstract = str(data.get("AbstractText") or "").strip()

    if abstract:
        items.append(
            {
                "source": "duckduckgo",
                "title": str(data.get("Heading") or term).strip(),
                "description": abstract,
                "url": str(data.get("AbstractURL") or "").strip(),
            }
        )

    for topic in _ddg_topics(data.get("RelatedTopics")):
        text = str(topic.get("Text") or "").strip()

        if not text:
            continue

        title, _, description = text.partition(" - ")
        items.append(
            {
                "source": "duckduckgo",
                "title": title.strip(),
                "description": description.strip() or text,
                "url": str(topic.get("FirstURL") or "").strip(),
            }
        )

        if len(items) >= limit:
            break

    return items[:limit]


def _wikidata(term: str, *, limit: int, timeout: float) -> list[dict]:
    url = "https://www.wikidata.org/w/api.php?" + urlencode(
        {
            "action": "wbsearchentities",
            "search": term,
            "language": "ru",
            "uselang": "ru",
            "format": "json",
            "limit": limit,
        }
    )
    data = _fetch_json(url, timeout)
    items: list[dict] = []

    for entry in data.get("search") or []:
        if not isinstance(entry, dict):
            continue

        title = str(entry.get("label") or entry.get("id") or "").strip()

        if not title:
            continue

        entity = str(entry.get("id") or "").strip()
        items.append(
            {
                "source": "wikidata",
                "title": title,
                "description": str(entry.get("description") or "").strip(),
                "url": str(
                    entry.get("concepturi")
                    or (f"https://www.wikidata.org/wiki/{entity}" if entity else "")
                ).strip(),
            }
        )

    return items[:limit]


def search(
    term: str,
    *,
    limit: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[dict]:
    """
    Look *term* up in the enabled providers.

    Returns ``[{"source", "title", "description", "url"}]``; an empty list when
    the lookup is disabled, the term is too short or every provider failed.
    """

    term = str(term or "").strip()

    if len(term) < 2:
        return []

    options = _options()

    if not options["enabled"]:
        return []

    limit = max(1, min(MAX_RESULTS, int(limit or options["max_results"])))

    providers = []

    if options["duckduckgo"]:
        providers.append(_duckduckgo)
    if options["wikidata"]:
        providers.append(_wikidata)

    results: list[dict] = []

    for provider in providers:
        try:
            results.extend(provider(term, limit=limit, timeout=timeout))
        except Exception:  # noqa: BLE001 - best effort, a provider may be down
            continue

    return results
