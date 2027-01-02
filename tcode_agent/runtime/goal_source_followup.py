"""Choose new evidence routes from this goal revision's actual receipts."""

import json
import re
from urllib.parse import parse_qs, urlsplit

from ..mcp.research_roles import operation, recorded, unique_role
from .source_receipts import normalize_doi, observed_source_records, source_url

BROWSER_READ = "browser_read"


def paper_pins(text):
    # A named example or a paper to exclude is not an instruction to research only that paper.
    if re.search(r"例如|排除|不要查|\b(?:exclude|for example)\b", text, re.I):
        return set()
    pmids = re.findall(r"(?:\bPMID\s*[:：#]?\s*|pubmed\.ncbi\.nlm\.nih\.gov/)(\d{1,12})\b", text, re.I)
    dois = re.findall(r"(?:\bDOI\s*[:：]?\s*|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/[A-Za-z0-9._;:/+()%\-]+)", text, re.I)
    pins = {("pmid", value) for value in pmids}
    for raw in dois:
        raw = raw.rstrip(".,;")
        if raw.count(")") > raw.count("("):
            raw = raw.removesuffix(")")
        if doi := normalize_doi(raw):
            pins.add(("doi", doi))
    return pins


def paper_keys(data):
    doi, pmid = normalize_doi(data.get("doi")), str(data.get("pmid") or "").strip()
    return ({("doi", doi)} if doi else set()) | ({("pmid", pmid)} if re.fullmatch(r"\d{1,12}", pmid) else set())


def download_allows_public_fallback(call):
    metadata = call.metadata or {}
    result = metadata.get("structuredContent")
    return (recorded(call) == "download" and not (metadata.get("execution_skipped") or metadata.get("synthetic"))
            and isinstance(result, dict) and result.get("ok") is False
            and (result.get("error_code") == "download_source_timeout" or bool(result.get("attempts"))
                 or result.get("pdf_url_status") in {"candidate_unverified", "unavailable"}))


def followup_arguments(name, row):
    if name == "websearch" or operation(name) == "search":
        return {"query": row["query"]}
    if name == BROWSER_READ:
        return {"url": row["browser_url"]}
    if name == "webfetch":
        return {"url": row["url"], "view": "evidence"}
    return {"doi": row["doi"]} if row.get("doi") else {"pmid": row["pmid"]}


def followup_key(name, row):
    return name + ":" + json.dumps(followup_arguments(name, row), sort_keys=True, ensure_ascii=False)


def permits_public_sources(text):
    return not re.search(
        r"(?:不要|不用|不许|不必|禁止|别)[^，。！？\n]{0,12}(?:联网|上网|外部来源)"
        r"|不允许联网|(?:仅|只)(?:用|看|根据|使用|依据)\s*(?:附件|本地|已提供|上传|我(?:的|上传)|这份)"
        r"|\b(?:offline|do not (?:go online|use external sources)|(?:use|read) only (?:the )?(?:attached|local|provided))\b", text, re.I,
    )


def source_origin(raw):
    try:
        parsed = urlsplit(raw if isinstance(raw, str) else "")
        if parsed.hostname and parsed.scheme in {"http", "https"} and parsed.username is None:
            return (parsed.scheme, parsed.hostname.rstrip("."), parsed.port or (443 if parsed.scheme == "https" else 80))
    except ValueError:
        pass
    return None


def source_search_plan(messages, objective, *, tool_names):
    """Recover a public search from actual requests, not arbitrary model-supplied actions."""
    from .public_web_lookup import needs_public_entry

    paper = bool(paper_pins(objective) or re.search(r"论文|文献|\b(?:papers?|literature)\b", objective, re.I))
    if not paper and not needs_public_entry(objective):
        return []
    tools = set(tool_names)
    attempted = set()
    query = ""
    for message in messages:
        if message.role != "tool":
            continue
        for call in message.tool_calls or []:
            meta = call.metadata or {}
            if meta.get("execution_skipped") or meta.get("synthetic"):
                continue
            attempted.add(call.tool_name)
            args = call.arguments or {}
            if call.tool_name == "websearch" and call.error:
                term = args.get("query")
            elif call.tool_name == "webfetch" and call.error and meta.get("source_route_unavailable"):
                raw = args.get("url")
                if not source_origin(raw):
                    continue
                url = urlsplit(raw)
                params = parse_qs(url.query)
                term = next((params[key][0] for key in ("query", "term", "q") if len(params.get(key, [])) == 1), "")
            else:
                continue
            if (isinstance(term, str) and 1 <= len(term.strip()) <= 200
                    and not re.search(r"[\x00-\x1f]|https?://|\S+@\S+|(?:^|\s)[~/]|(?:token|password|secret|api[-_ ]?key)\s*[:=]", term, re.I)):
                query = term.strip()
    route = unique_role(tools, "search") if paper else "websearch"
    return [{"query": query, "routes": [route]}] if query and route in tools - attempted else []


def source_followup_plan(messages, candidate, *, tool_names, pins=(), claimed=(), browser=False):
    from ..browser.fallback import can_retry_public_page

    available = set(tool_names)
    pins, claimed = set(pins), set(claimed)
    reads = set()
    unavailable = set()
    denied = set()
    verified = set()
    downloads, resolved, fallback_ids = set(), set(), set()
    sources = {}
    landings = {}
    for message in messages:
        if message.role != "tool":
            continue
        for call in message.tool_calls or []:
            meta = call.metadata or {}
            if meta.get("execution_skipped") or meta.get("synthetic"):
                continue
            args = call.arguments or {}
            if call.tool_name == "webfetch":
                if call.error and (origin := source_origin(args.get("url"))):
                    if meta.get("source_route_unavailable"):
                        unavailable.add(origin)
                    if meta.get("source_address_denied") or re.search(r"status code: (?:401|402|403|429)\b", str(call.error)):
                        denied.add(origin)
                url = source_url(args.get("url"))
                if url:
                    reads.add(url)
                    if not call.error and "body" in (meta.get("observed_source_levels") or []):
                        verified.add(url)
            elif recorded(call) == "download":
                ids = paper_keys(args)
                downloads |= ids
                if download_allows_public_fallback(call):
                    fallback_ids |= ids
                for key in ("url", "pdf_url"):
                    if url := source_url(args.get(key)):
                        downloads.add(url)
            elif recorded(call) == "resolve":
                resolved |= paper_keys(args)
            for row in observed_source_records(call):
                if row.get("level") in {"metadata", "abstract"} and (url := source_url(row.get("url"))):
                    observed = sources.setdefault(url, {"url": url, "doi": normalize_doi(row.get("doi")),
                                                        "title": row.get("title", "")})
                    if row.get("pmid") and not observed.get("pmid"):
                        observed["pmid"] = row["pmid"]
                    for landing in (row.get("landing_url"), *row.get("landing_urls", ())):
                        if landing and landing not in landings.setdefault(url, []) and len(landings[url]) < 4:
                            landings[url].append(landing)
            if call.tool_name == "websearch" and not call.error:
                candidates = meta.get("public_candidate_urls")
                for raw in candidates[:10] if isinstance(candidates, list) else []:
                    if url := source_url(raw):
                        sources.setdefault(url, {"url": url, "doi": "", "title": ""})
    # A cited source takes precedence over incidental results. The assistant's
    # draft is used for ranking only, never as URL authority.
    text = candidate.casefold()
    cited = [row for row in sources.values() if (
        row["url"].casefold() in text or bool(row["doi"] and row["doi"] in text)
        or bool(row["title"] and row["title"].casefold() in text)
    )]
    ordered = ([row for row in sources.values() if paper_keys(row) & pins] if pins else cited or list(sources.values()))
    resolve = unique_role(available, "resolve")
    download = unique_role(available, "download")
    if pins and resolve:
        seen = set().union(*(paper_keys(row) for row in ordered))
        for field, identifier in sorted(pins - seen - resolved):
            row = {field: identifier, "routes": [resolve]}
            if followup_key(resolve, row) not in claimed:
                return [row]
    plan, browser_plan = [], []
    for row in ordered:
        ids = paper_keys(row)
        url = row["url"]
        if url in verified:
            continue
        routes = []
        if "webfetch" in available and url not in reads and source_origin(url) not in unavailable:
            routes.append("webfetch")
        if download and ids and not ids & downloads and url not in downloads:
            routes.append(download)
        routes = [name for name in routes if followup_key(name, row) not in claimed]
        if routes:
            plan.append({**row, "routes": routes})
        if browser and ids & fallback_ids:
            for landing in dict.fromkeys([*landings.get(url, ()), url]):
                # DOI redirects are not directly readable within the browser's origin scope.
                if (can_retry_public_page(landing) and urlsplit(landing).hostname not in {"doi.org", "dx.doi.org"}
                        and source_origin(landing) not in denied):
                    action = {**row, "browser_url": landing, "routes": [BROWSER_READ]}
                    if followup_key(BROWSER_READ, action) not in claimed:
                        browser_plan.append(action)
        if len(plan) >= 3:
            break
    # Once the approved downloader is exhausted, prefer its eligible public
    # landing page to another metadata fetch. Address-denied pages are skipped by the host.
    return browser_plan[:4] + plan


def followup_call_allowed(call, plan, *, user_supplied_only=False):
    if user_supplied_only:
        return False
    args = call.arguments or {}
    name = call.tool_name
    if name == "websearch" or operation(name) == "search":
        return set(args) == {"query"} and any(name in row["routes"] and args["query"] == row.get("query") for row in plan)
    url = source_url(args.get("url") or args.get("pdf_url"))
    role = operation(name)
    if name.startswith("mcp_") and role not in {"resolve", "download"}:
        return False
    if role == "resolve":
        return any(name in row["routes"] and args == followup_arguments(name, row) for row in plan)
    return any(name in row["routes"] and "url" in row and (
        url == row["url"] if name == "webfetch" else
        args == followup_arguments(name, row)
    ) for row in plan)
