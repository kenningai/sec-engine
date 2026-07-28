"""SEC Engine — LLM-optimized SEC EDGAR MCP server.

9 tools, each a thin wrapper around SEC's public JSON APIs:
  resolve          → company identity
  filings          → filing navigation
  search_filings   → full-text search across every filer
  snapshot         → latest key metrics + concept discovery
  concept_history  → time series for one metric
  cross_company    → peer comparison across all filers
  filing_section   → Item-structured narrative text (10-K / 10-Q)
  filing_documents → list every file in a filing's archive
  filing_document  → read any file in any filing, of any form type
"""

from __future__ import annotations

import os

import httpx
from mcp.server.fastmcp import FastMCP

from .edgar import EdgarClient

USER_AGENT = os.environ.get("SEC_EDGAR_USER_AGENT", "SEC-Engine/0.1 (sec-engine-mcp)")

mcp = FastMCP(
    "sec-engine",
    instructions=(
        "SEC EDGAR data for financial analysis. "
        "Start with resolve() to get a CIK, then use snapshot() for key metrics, "
        "concept_history() for time series, or filings() + filing_section() for narrative content. "
        "filing_section() only handles Item-structured 10-K/10-Q text. For every other form "
        "— 144, 4, N-CSR, 424B3, DEF 14A, 8-K — use filing_documents() to list the archive and "
        "filing_document() to read a file; XML filings come back as structured data. "
        "search_filings() finds filings across all filers by phrase and returns the CIK and "
        "filename needed to fetch them. "
        "All data comes directly from SEC.gov with no authentication required."
    ),
)

client = EdgarClient(USER_AGENT)


@mcp.tool()
async def resolve(identifier: str) -> dict:
    """Resolve a ticker symbol or CIK to full company identity.

    Returns CIK, name, SIC code, fiscal year end, tickers, exchanges.
    Call this first to confirm you have the right entity.

    Args:
        identifier: Ticker symbol (e.g. 'AAPL') or CIK number (e.g. '320193')
    """
    try:
        cik = await client.resolve_cik(identifier)
    except ValueError as e:
        return {"error": str(e)}

    try:
        subs = await client.submissions(cik)
    except httpx.HTTPStatusError as e:
        return {"error": f"SEC API returned {e.response.status_code} for CIK {cik}"}

    return {
        "cik": cik,
        "name": subs.get("name"),
        "entity_type": subs.get("entityType"),
        "sic": subs.get("sic"),
        "sic_description": subs.get("sicDescription"),
        "tickers": subs.get("tickers", []),
        "exchanges": subs.get("exchanges", []),
        "fiscal_year_end": subs.get("fiscalYearEnd"),
        "category": subs.get("category"),
    }


@mcp.tool()
async def filings(
    identifier: str,
    form_type: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 20,
) -> dict:
    """List SEC filings for a company.

    Returns accession numbers needed by filing_section() and other metadata.

    Args:
        identifier: Ticker symbol or CIK number
        form_type: Filter by form type — '10-K', '10-Q', '8-K', '4', 'DEF 14A', etc.
        start_date: Only filings on or after this date (YYYY-MM-DD)
        end_date: Only filings on or before this date (YYYY-MM-DD)
        limit: Max results (default 20)
    """
    try:
        cik = await client.resolve_cik(identifier)
        subs = await client.submissions(cik)
    except (ValueError, httpx.HTTPStatusError) as e:
        return {"error": str(e)}

    recent = subs.get("filings", {}).get("recent", {})
    accs = recent.get("accessionNumber", [])
    forms = recent.get("form", [])
    dates = recent.get("filingDate", [])
    reports = recent.get("reportDate", [])
    docs = recent.get("primaryDocument", [])

    results = []
    for i in range(len(accs)):
        if form_type and forms[i] != form_type:
            continue
        if start_date and dates[i] < start_date:
            continue
        if end_date and dates[i] > end_date:
            continue
        results.append({
            "accession_number": accs[i],
            "form_type": forms[i],
            "filing_date": dates[i],
            "report_date": reports[i] if i < len(reports) else None,
            "primary_document": docs[i] if i < len(docs) else None,
        })
        if len(results) >= limit:
            break

    return {
        "cik": cik,
        "name": subs.get("name"),
        "count": len(results),
        "filings": results,
    }


@mcp.tool()
async def search_filings(
    query: str,
    forms: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    ciks: str | None = None,
    limit: int = 20,
) -> dict:
    """Full-text search across every EDGAR filing from 2001 onward.

    Use this when you don't already know which company filed something, or when
    the filer differs from the issuer — Form 144s, Form 4s and SC 13D/G filings
    are submitted by sellers and holders, not by the company itself, so they
    won't appear under the issuer in filings().

    Every hit returns the archive_cik and document needed to read it:
    pass them straight to filing_document(). This is the entry point when you
    have no accession number yet.

    Args:
        query: Phrase to search. Wrap in double quotes for an exact phrase.
        forms: Comma-separated form types to restrict to — '144', '4', 'N-CSR', '8-K'
        start_date: Filed on or after this date (YYYY-MM-DD)
        end_date: Filed on or before this date (YYYY-MM-DD)
        ciks: Comma-separated zero-padded CIKs to restrict to (e.g. '0001867090')
        limit: Max hits returned (default 20)
    """
    try:
        data = await client.full_text_search(
            query, forms=forms, start_date=start_date,
            end_date=end_date, ciks=ciks,
        )
    except httpx.HTTPStatusError as e:
        return {"error": f"EDGAR full-text search returned {e.response.status_code}"}

    hits = data.get("hits", {})
    results = []
    for hit in hits.get("hits", [])[:limit]:
        src = hit.get("_source", {})
        raw_id = hit.get("_id", "")
        accession, _, document = raw_id.partition(":")
        hit_ciks = src.get("ciks", [])
        results.append({
            "accession_number": accession,
            "document": document or None,
            "form_type": src.get("form"),
            "filing_date": src.get("file_date"),
            "ciks": hit_ciks,
            "archive_cik": int(hit_ciks[0]) if hit_ciks else None,
            "filers": src.get("display_names", []),
        })

    return {
        "query": query,
        "total_matches": hits.get("total", {}).get("value", 0),
        "showing": len(results),
        "results": results,
    }


@mcp.tool()
async def filing_documents(identifier: str, accession_number: str) -> dict:
    """List every file inside a filing's archive directory.

    Works for all form types. Call this when you have an accession number but
    don't know what's in the filing — exhibits, certifications, XBRL data files
    and the primary document all appear here. Then read one with filing_document().

    identifier must be a CIK that is a party to the filing (the issuer or the
    filer). The filing agent whose number prefixes the accession is usually not
    a party — if you get a 404, use the archive_cik from search_filings().

    Args:
        identifier: Ticker or CIK of a party to the filing
        accession_number: Filing accession number, with or without dashes
    """
    try:
        cik = await client.resolve_cik(identifier)
    except ValueError as e:
        return {"error": str(e)}

    try:
        items = await client.filing_index(cik, accession_number)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return {
                "error": f"No archive at CIK {cik} for {accession_number}",
                "hint": "CIK must be a party to the filing. Use search_filings() to get archive_cik.",
            }
        return {"error": f"SEC returned {e.response.status_code}"}

    return {
        "cik": cik,
        "accession_number": accession_number,
        "primary_document": client.pick_primary(items, accession_number),
        "documents": [
            {
                "name": i.get("name"),
                "size": int(i.get("size") or 0),
                "last_modified": i.get("last-modified"),
            }
            for i in items
        ],
    }


@mcp.tool()
async def filing_document(
    identifier: str,
    accession_number: str,
    filename: str | None = None,
    contains: str | None = None,
    offset: int = 0,
    max_chars: int = 50_000,
) -> dict:
    """Read any document from any filing, of any form type.

    This is the general-purpose reader. Unlike filing_section(), it makes no
    assumption about Item structure, so it opens the forms that have none:
    Form 144 and Form 4 (XML), N-CSR, 424B3, DEF 14A, DEF 14C, 8-K, exhibits.

    Output depends on the file type:
      .xml  → parsed into nested structured data under 'data'. Repeated rows
              (Form 144 Table II sales, Form 4 transactions) become arrays.
      .htm  → HTML stripped to clean text under 'content'
      other → raw text under 'content'

    Prospectuses and N-CSRs run to several megabytes. Reading one linearly is
    impractical, so pass contains= to jump straight to a phrase — it returns
    context windows around each match instead of the head of the document.
    Use offset= to page through sequentially when you do want the whole thing.

    Args:
        identifier: Ticker or CIK of a party to the filing
        accession_number: Filing accession number, with or without dashes
        filename: Specific file to read (omit for the filing's primary document)
        contains: Phrase to locate — returns excerpts around each match
        offset: Character offset to start reading from (ignored when contains is set)
        max_chars: Max characters of text returned (default 50000)
    """
    try:
        cik = await client.resolve_cik(identifier)
    except ValueError as e:
        return {"error": str(e)}

    try:
        doc = await client.resolve_document(cik, accession_number, filename)
    except httpx.HTTPStatusError as e:
        return {"error": f"Failed to look up filing: {e.response.status_code}"}

    if not doc:
        return {
            "error": f"Could not determine a document for {accession_number}",
            "hint": "Use filing_documents() to list the archive, then pass filename.",
        }

    try:
        raw = await client.archive_file(cik, accession_number, doc)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return {
                "error": f"'{doc}' not found in {accession_number} under CIK {cik}",
                "hint": "Use filing_documents() to list what the archive actually contains.",
            }
        return {"error": f"Failed to fetch document: {e.response.status_code}"}

    result: dict = {
        "cik": cik,
        "accession_number": accession_number,
        "document": doc,
        "bytes": len(raw),
    }

    lower = doc.lower()
    if lower.endswith(".xml"):
        try:
            result["data"] = client.xml_to_dict(raw)
            return result
        except Exception as e:
            result["parse_error"] = f"XML parse failed ({e}); returning raw text"
            text = raw
    elif lower.endswith((".htm", ".html")):
        text = client.html_to_text(raw)
    else:
        text = raw

    result["characters"] = len(text)

    if contains:
        excerpts = client.find_excerpts(text, contains)
        result["contains"] = contains
        result["match_count"] = len(excerpts)
        result["excerpts"] = excerpts
        if not excerpts:
            result["hint"] = "Phrase not found. Try a shorter or differently-cased fragment."
        return result

    chunk = text[offset : offset + max_chars]
    result["offset"] = offset
    result["content"] = chunk
    result["truncated"] = offset + len(chunk) < len(text)
    return result


@mcp.tool()
async def snapshot(identifier: str) -> dict:
    """Get key financial metrics and discover all available XBRL concepts.

    Returns latest values for ~20 common metrics (revenue, net income, assets, etc.)
    plus a complete index of every XBRL concept the company reports.
    Use concept names with concept_history() for detailed time series.

    key_metrics reflects the most recent filing that reported each concept — this
    may be a 10-K rather than the latest 10-Q, and some metrics may be stale if
    the company retired that XBRL tag. Treat key_metrics as orientation for concept
    discovery, not as current financial position. The available_concepts list is the
    primary output — use it as the lookup table for concept_history() calls.

    Args:
        identifier: Ticker symbol or CIK number
    """
    try:
        cik = await client.resolve_cik(identifier)
        facts = await client.company_facts(cik)
    except (ValueError, httpx.HTTPStatusError) as e:
        return {"error": str(e)}

    return {
        "cik": cik,
        "name": facts.get("entityName"),
        "key_metrics": client.extract_snapshot(facts),
        "available_concepts": client.extract_concept_index(facts),
    }


@mcp.tool()
async def concept_history(
    identifier: str,
    concept: str,
    taxonomy: str = "us-gaap",
    form_type: str | None = None,
    start_year: int | None = None,
    end_year: int | None = None,
) -> dict:
    """Get the full time series for one XBRL concept across all filings.

    This is the core temporal analysis tool. Returns every reported value
    for a concept across time, directly from SEC XBRL data.

    Use snapshot() to discover available concept names.

    Common concepts: Revenues, NetIncomeLoss, Assets, Liabilities,
    StockholdersEquity, EarningsPerShareDiluted, CashAndCashEquivalentsAtCarryingValue,
    OperatingIncomeLoss, CommonStockSharesOutstanding, LongTermDebt.

    Concept discontinuities are common. Companies reclassify XBRL tags at
    accounting transitions or filing boundaries — a concept may show data
    through year X then silently stop. This doesn't mean the metric disappeared;
    the company renamed the tag. Recovery pattern: (1) run snapshot() to find the
    current concept name, (2) run concept_history on both old and new concepts,
    (3) validate the seam using overlapping period entries — matching values
    confirm continuity.

    Raw output mixes isolated quarters and YTD cumulative values. Entries with
    a frame field like CY2024Q3 are isolated single-quarter values. Entries
    without frame (or with year-only frames like CY2024) are cumulative YTD.
    For quarter-over-quarter analysis, filter to frame-tagged entries matching
    CY{year}Q{n}. For annual comparison, filter to form_type='10-K'.

    Args:
        identifier: Ticker symbol or CIK number
        concept: XBRL concept name (e.g. 'Revenues', 'Assets', 'NetIncomeLoss')
        taxonomy: XBRL taxonomy (default 'us-gaap'; also 'dei', 'ifrs-full', 'srt')
        form_type: Filter to specific form — '10-K' for annual, '10-Q' for quarterly
        start_year: Filter to fiscal years >= this
        end_year: Filter to fiscal years <= this
    """
    try:
        cik = await client.resolve_cik(identifier)
    except ValueError as e:
        return {"error": str(e)}

    try:
        data = await client.company_concept(cik, concept, taxonomy)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return {
                "error": f"Concept '{concept}' not found for this company in {taxonomy}",
                "hint": "Use snapshot() to discover available concept names",
            }
        return {"error": f"SEC API returned {e.response.status_code}"}

    result_units: dict[str, list] = {}
    for unit_name, datapoints in data.get("units", {}).items():
        filtered = datapoints
        if form_type:
            filtered = [d for d in filtered if d.get("form") == form_type]
        if start_year:
            filtered = [d for d in filtered if (d.get("fy") or 0) >= start_year]
        if end_year:
            filtered = [d for d in filtered if (d.get("fy") or 9999) <= end_year]
        filtered.sort(key=lambda d: d.get("end", ""))
        result_units[unit_name] = filtered

    return {
        "cik": cik,
        "entity": data.get("entityName"),
        "concept": concept,
        "taxonomy": taxonomy,
        "label": data.get("label"),
        "description": data.get("description"),
        "units": result_units,
    }


@mcp.tool()
async def cross_company(
    concept: str,
    year: int,
    quarter: int | None = None,
    instantaneous: bool = False,
    currency: str = "USD",
    taxonomy: str = "us-gaap",
    limit: int = 100,
) -> dict:
    """Compare one financial metric across ALL reporting companies for a period.

    Uses the SEC XBRL frames API. Powerful for peer analysis and sector screening.

    Period logic:
    - Annual: year=2024 → CY2024 (income/cash flow items)
    - Quarterly: year=2024, quarter=3 → CY2024Q3
    - Instantaneous: add instantaneous=True for balance sheet items (Assets, Liabilities)

    instantaneous must match the nature of the concept. The SEC frames API
    separates period metrics (income statement, cash flow — measured over a span
    of time) from instantaneous metrics (balance sheet — measured at a point in
    time). Balance sheet items (Assets, Liabilities, Equity) require
    instantaneous=True. Income statement and cash flow items require
    instantaneous=False (default). Mismatch returns empty results silently —
    if you get zero companies back, check this flag first.

    Args:
        concept: XBRL concept name (e.g. 'Assets', 'Revenues', 'NetIncomeLoss')
        year: Calendar year
        quarter: Quarter 1-4 (omit for annual)
        instantaneous: True for point-in-time (balance sheet), False for period (income/CF)
        currency: Currency code (default 'USD')
        taxonomy: XBRL taxonomy (default 'us-gaap')
        limit: Max companies returned, sorted by absolute value descending (default 100)
    """
    period = f"CY{year}"
    if quarter:
        period += f"Q{quarter}"
    if instantaneous:
        period += "I"

    try:
        data = await client.frames(concept, period, currency, taxonomy)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return {
                "error": f"No data for {concept}/{period}. Check concept name and period format.",
                "hint": "Balance sheet items need instantaneous=True. Income items don't.",
            }
        return {"error": f"SEC API returned {e.response.status_code}"}

    entries = data.get("data", [])
    entries.sort(key=lambda e: abs(e.get("val", 0)), reverse=True)
    truncated = entries[:limit]

    return {
        "concept": concept,
        "period": period,
        "label": data.get("label"),
        "description": data.get("description"),
        "total_companies": data.get("pts", len(entries)),
        "showing": len(truncated),
        "data": [
            {
                "cik": e.get("cik"),
                "entity": e.get("entityName"),
                "value": e.get("val"),
                "end": e.get("end"),
            }
            for e in truncated
        ],
    }


@mcp.tool()
async def filing_section(
    identifier: str,
    accession_number: str,
    section: str | None = None,
) -> dict:
    """Extract a narrative section from a 10-K or 10-Q filing as clean text.

    If section is omitted, returns a list of sections found in the filing.
    Use filings() first to get the accession_number.

    This tool parses Item headers, so it only works on Item-structured filings
    — 10-K, 10-Q, and some 8-Ks. For Form 144, Form 4, N-CSR, 424B3, DEF 14A
    or any exhibit, use filing_document() instead.

    Sections can be specified by Item number or common name:
      '7' or 'mda'          → Management's Discussion and Analysis
      '1A' or 'risk factors' → Risk Factors
      '1' or 'business'      → Business Description
      '1C' or 'cybersecurity' → Cybersecurity
      '8' or 'financial statements' → Financial Statements
      '9A' or 'controls'     → Controls and Procedures

    ⚠ Item numbers differ by form type. MD&A is Item 7 in 10-K but Item 2
    in 10-Q. The aliases 'mda' and 'md&a' are form-aware — they resolve to
    the correct item based on what the filing actually contains. Numeric item
    references (e.g. '7') are NOT remapped. When working with 10-Q filings,
    omit section first to see available items, then request by number or alias.

    Args:
        identifier: Ticker symbol or CIK number
        accession_number: Filing accession number (from filings() tool)
        section: Item number or name (omit to list available sections)
    """
    try:
        cik = await client.resolve_cik(identifier)
    except ValueError as e:
        return {"error": str(e)}

    # Find and fetch the primary HTML document
    try:
        primary_doc = await client.resolve_document(cik, accession_number)
    except httpx.HTTPStatusError as e:
        return {"error": f"Failed to look up filing: {e.response.status_code}"}

    if not primary_doc:
        return {"error": f"Primary document not found for {accession_number}"}

    try:
        html = await client.archive_file(cik, accession_number, primary_doc)
    except httpx.HTTPStatusError as e:
        return {"error": f"Failed to fetch document: {e.response.status_code}"}

    # Parse sections from HTML
    sections = client.parse_filing_sections(html)

    if not sections:
        return {
            "error": "No Item headers found — this filing is not Item-structured.",
            "hint": (
                "Read it with filing_document(identifier, accession_number) instead. "
                "That tool handles every form type, including XML filings like "
                "Form 144 and Form 4."
            ),
            "accession_number": accession_number,
            "document": primary_doc,
            "document_size": len(html),
        }

    if section is None:
        return {
            "cik": cik,
            "accession_number": accession_number,
            "sections": {
                k: {"title": v["title"], "characters": len(v["content"])}
                for k, v in sorted(sections.items())
            },
        }

    key = client.resolve_section_key(section, available_items=list(sections.keys()))
    if key not in sections:
        return {
            "error": f"Section '{section}' (Item {key}) not found in this filing",
            "available": list(sections.keys()),
        }

    content = sections[key]["content"]
    truncated = False
    if len(content) > 50_000:
        content = content[:50_000]
        truncated = True

    return {
        "cik": cik,
        "accession_number": accession_number,
        "item": key,
        "title": sections[key]["title"],
        "content": content,
        "characters": len(sections[key]["content"]),
        "truncated": truncated,
    }


def main():
    transport = os.environ.get("SEC_ENGINE_TRANSPORT", "stdio")
    host = os.environ.get("SEC_ENGINE_HOST", "127.0.0.1")
    port = int(os.environ.get("SEC_ENGINE_PORT", "8000"))
    path = os.environ.get("SEC_ENGINE_PATH", "/mcp")

    if transport == "streamable-http":
        from mcp.server.transport_security import TransportSecuritySettings

        allowed = os.environ.get("SEC_ENGINE_ALLOWED_HOSTS", "")
        if allowed == "*":
            security = TransportSecuritySettings(
                enable_dns_rebinding_protection=False,
            )
        elif allowed:
            security = TransportSecuritySettings(
                allowed_hosts=[h.strip() for h in allowed.split(",")],
            )
        else:
            security = None

        mcp.settings.host = host
        mcp.settings.port = port
        mcp.settings.streamable_http_path = path
        mcp.settings.transport_security = security
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")
