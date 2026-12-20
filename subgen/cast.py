"""Resolve movie credits for the TV without depending on browser CORS."""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import re
from urllib.parse import quote

import requests

HEADERS = {"User-Agent": "StremioTV/1.0 (https://github.com/batatinhafcbatatinha-pixel/stremio-tv)"}
LOOKUPS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cast")


def lookup(url, **params):
    response = requests.get(url, params=params, headers=HEADERS, timeout=3)
    response.raise_for_status()
    return response.json()


def credits(imdb, dubbed):
    lang = "pt-br,pt,mul,en" if dubbed else "en,mul,pt"
    query = """SELECT ?actor ?actorLabel ?roleLabel ?image WHERE {
      ?film wdt:P345 "%s" .
      { ?film p:P161 ?stmt . ?stmt ps:P161 ?actor . }
      UNION { ?film p:P725 ?stmt . ?stmt ps:P725 ?actor . }
      OPTIONAL { ?stmt pq:P453 ?role . }
      OPTIONAL { ?actor wdt:P18 ?image . }
      SERVICE wikibase:label { bd:serviceParam wikibase:language "%s". }
    } LIMIT 80""" % (imdb, lang)
    rows = lookup("https://query.wikidata.org/sparql", format="json", query=query)
    actors = {}
    for row in rows["results"]["bindings"]:
        name = row.get("actorLabel", {}).get("value")
        if not name or re.fullmatch(r"Q[0-9]+", name):
            continue
        role = row.get("roleLabel", {}).get("value")
        photo = row.get("image", {}).get("value")
        actors[name] = {"actor": name, "character": role if role and not re.fullmatch(r"Q[0-9]+", role) else None,
                        "photo": photo.replace("http:", "https:") + "?width=240" if photo else None}
    return actors


@lru_cache(maxsize=500)
def portrait(name):
    try:
        rows = lookup("https://api.tvmaze.com/search/people", q=name)
        matches = [r["person"] for r in rows if r["person"]["name"].casefold() == name.casefold()]
        if len(matches) == 1 and matches[0].get("image"):
            return matches[0]["image"]["medium"]
    except (requests.RequestException, KeyError, ValueError, TypeError):
        pass
    data = lookup("https://en.wikipedia.org/api/rest_v1/page/summary/" + quote(name.replace(" ", "_"), safe=""))
    if data.get("type") == "standard" and data.get("title", "").casefold() == name.casefold():
        return data["thumbnail"]["source"]
    raise ValueError("no unique portrait")


def resolve(imdb, billing, dubbed=False):
    if not re.fullmatch(r"tt[0-9]{5,12}", imdb):
        return []
    try:
        actors = credits(imdb, dubbed)
    except (requests.RequestException, KeyError, ValueError, TypeError):
        actors = {}
    if not actors and not billing:
        try:
            billing = lookup(f"https://v3-cinemeta.strem.io/meta/movie/{imdb}.json")["meta"]["cast"]
        except (requests.RequestException, KeyError, ValueError, TypeError):
            return []
    names = list(dict.fromkeys(n for n in [*billing, *actors] if isinstance(n, str) and 0 < len(n) <= 90))
    # Prefer TVmaze portraits for the leads. Commons file redirects can
    # return 403 even when the credit query itself succeeds.
    futures = {name: LOOKUPS.submit(portrait, name) for name in names[:8]}
    result = []
    for name in names[:30]:
        member = actors.get(name, {"actor": name, "character": None, "photo": None})
        if name in futures:
            try:
                member["photo"] = futures[name].result(timeout=4)
            except (TimeoutError, requests.RequestException, KeyError, ValueError, TypeError):
                pass
        if member["photo"]:
            result.append(member)
    return result
