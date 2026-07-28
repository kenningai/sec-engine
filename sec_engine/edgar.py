"""SEC EDGAR public API client.

Thin wrapper around data.sec.gov JSON APIs. No auth required — just a User-Agent string.
Rate limited to 10 req/sec per SEC policy.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

SEC_DATA = "https://data.sec.gov"
SEC_WWW = "https://www.sec.gov"
TICKERS_URL = f"{SEC_WWW}/files/company_tickers.json"
EFTS_SEARCH = "https://efts.sec.gov/LATEST/search-index"

# Archive files that are EDGAR scaffolding, never the filing's own content.
_SCAFFOLD_SUFFIXES = (
    "-index.html",
    "-index-headers.html",
    ".xsd",
    ".jpg",
    ".png",
    ".gif",
    ".xlsx",
)

# Key us-gaap concepts for the snapshot tool
KEY_CONCEPTS = [
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "NetIncomeLoss",
    "OperatingIncomeLoss",
    "GrossProfit",
    "CostOfGoodsAndServicesSold",
    "Assets",
    "AssetsCurrent",
    "Liabilities",
    "LiabilitiesCurrent",
    "StockholdersEquity",
    "CashAndCashEquivalentsAtCarryingValue",
    "EarningsPerShareBasic",
    "EarningsPerShareDiluted",
    "CommonStockSharesOutstanding",
    "LongTermDebt",
    "LongTermDebtNoncurrent",
    "NetCashProvidedByOperatingActivities",
    "PaymentsOfDividends",
    "ResearchAndDevelopmentExpense",
]

# Section aliases for filing_section tool.
# Aliases that map to different items depending on form type use a tuple:
#   (10-K item, 10-Q item)  — resolve_section_key picks the right one.
SECTION_ALIASES: dict[str, str | tuple[str, str]] = {
    "business": "1",
    "risk factors": "1A",
    "risk": "1A",
    "cybersecurity": "1C",
    "properties": "2",
    "legal": "3",
    "legal proceedings": "3",
    "mda": ("7", "2"),
    "md&a": ("7", "2"),
    "management discussion": ("7", "2"),
    "management's discussion": ("7", "2"),
    "market risk": "7A",
    "quantitative": "7A",
    "financial statements": "8",
    "controls": "9A",
    "controls and procedures": "9A",
}

# Zero-width joiners litter inline-XBRL figures and break numeric parsing.
_ZERO_WIDTH = re.compile(r"[​‌‍﻿]")

# Geometric-layout filings: a PDF rendered as page images with absolutely
# positioned text laid over them. Every run carries its own top/left, so the
# reading order is recoverable from coordinates — and only from coordinates,
# since DOM order does not follow the visual page.
_STYLE_COORD = re.compile(r"(top|left):(-?[\d.]+)px")
_STYLE_FONT_SIZE = re.compile(r"font-size:([\d.]+)px")
_GEOMETRIC_MIN_RATIO = 0.5   # share of divs that must be positioned
_GEOMETRIC_MIN_RUNS = 200    # below this, not worth the alternate path
_COLUMN_GAP_EMS = 2.5        # horizontal gap that reads as a column break
_WORD_GAP_EMS = 0.30         # smaller gap that still separates two tokens
_LINE_TOLERANCE_EMS = 0.5    # vertical spread still counted as one line

# Tags that end a line of text, vs. cells that only need separating.
_BLOCK_TAGS = (
    "p", "div", "br", "tr", "table", "li", "ul", "ol", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "blockquote",
)
_CELL_TAGS = ("td", "th")

# Regex for Item headers in SEC filings
ITEM_HEADER = re.compile(
    r"^[\s]*(?:ITEM|Item)\s+(\d+[A-Ca-c]?)[\.\s:]+[-\u2014\u2013]?\s*(.+?)$",
    re.MULTILINE,
)


class EdgarClient:
    """Async client for SEC EDGAR public APIs."""

    def __init__(self, user_agent: str):
        self.user_agent = user_agent
        self._headers = {
            "User-Agent": user_agent,
            "Accept-Encoding": "gzip, deflate",
        }
        self._semaphore = asyncio.Semaphore(10)
        self._ticker_map: dict[str, int] | None = None
        self._http: httpx.AsyncClient | None = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                headers=self._headers,
                timeout=30.0,
                follow_redirects=True,
            )
        return self._http

    async def _get(self, url: str) -> httpx.Response:
        async with self._semaphore:
            r = await self._client().get(url)
            r.raise_for_status()
            return r

    async def _json(self, url: str) -> dict:
        return (await self._get(url)).json()

    async def _text(self, url: str) -> str:
        return (await self._get(url)).text

    # ── Identity ──────────────────────────────────────────────────────

    async def _load_tickers(self) -> dict[str, int]:
        if self._ticker_map is None:
            raw = await self._json(TICKERS_URL)
            self._ticker_map = {
                v["ticker"].upper(): int(v["cik_str"]) for v in raw.values()
            }
        return self._ticker_map

    async def resolve_cik(self, identifier: str) -> int:
        """Ticker or CIK string -> integer CIK."""
        clean = identifier.strip().upper()
        try:
            return int(clean)
        except ValueError:
            tmap = await self._load_tickers()
            if clean in tmap:
                return tmap[clean]
            raise ValueError(f"Unknown ticker: {identifier}")

    @staticmethod
    def pad_cik(cik: int) -> str:
        return str(cik).zfill(10)

    # ── SEC Data APIs ─────────────────────────────────────────────────

    async def submissions(self, cik: int) -> dict:
        """Filing history and company metadata."""
        return await self._json(
            f"{SEC_DATA}/submissions/CIK{self.pad_cik(cik)}.json"
        )

    async def company_facts(self, cik: int) -> dict:
        """All XBRL financial facts for a company."""
        return await self._json(
            f"{SEC_DATA}/api/xbrl/companyfacts/CIK{self.pad_cik(cik)}.json"
        )

    async def company_concept(
        self, cik: int, concept: str, taxonomy: str = "us-gaap"
    ) -> dict:
        """Time series for one XBRL concept."""
        return await self._json(
            f"{SEC_DATA}/api/xbrl/companyconcept/"
            f"CIK{self.pad_cik(cik)}/{taxonomy}/{concept}.json"
        )

    async def frames(
        self,
        concept: str,
        period: str,
        currency: str = "USD",
        taxonomy: str = "us-gaap",
    ) -> dict:
        """One concept across all companies for a period."""
        return await self._json(
            f"{SEC_DATA}/api/xbrl/frames/{taxonomy}/{concept}/{currency}/{period}.json"
        )

    async def archive_file(self, cik: int, accession: str, filename: str) -> str:
        """Fetch a specific document from a filing archive."""
        acc_clean = accession.replace("-", "")
        url = f"{SEC_WWW}/Archives/edgar/data/{cik}/{acc_clean}/{filename}"
        return await self._text(url)

    async def filing_index(self, cik: int, accession: str) -> list[dict]:
        """List every file in a filing's archive directory.

        The archive lives under any CIK that is a *party* to the filing —
        issuer or filer. The filing agent's CIK (the accession number prefix)
        is not a party and will 404.
        """
        acc_clean = accession.replace("-", "")
        url = f"{SEC_WWW}/Archives/edgar/data/{cik}/{acc_clean}/index.json"
        data = await self._json(url)
        return data.get("directory", {}).get("item", [])

    async def full_text_search(
        self,
        query: str,
        forms: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        ciks: str | None = None,
    ) -> dict:
        """EDGAR full-text search across all filers (2001-present)."""
        params: dict[str, str] = {"q": query}
        if forms:
            params["forms"] = forms
        if start_date:
            params["startdt"] = start_date
        if end_date:
            params["enddt"] = end_date
        if ciks:
            params["ciks"] = ciks
        async with self._semaphore:
            r = await self._client().get(EFTS_SEARCH, params=params)
            r.raise_for_status()
            return r.json()

    # ── Helpers ────────────────────────────────────────────────────────

    async def find_primary_doc(self, cik: int, accession: str) -> str | None:
        """Look up the primary document filename from submissions."""
        subs = await self.submissions(cik)
        recent = subs.get("filings", {}).get("recent", {})
        accs = recent.get("accessionNumber", [])
        docs = recent.get("primaryDocument", [])
        for i, acc in enumerate(accs):
            if acc == accession and i < len(docs):
                return docs[i]
        return None

    async def resolve_document(
        self, cik: int, accession: str, filename: str | None = None
    ) -> str | None:
        """Pick which file in a filing to read.

        Explicit filename wins. Otherwise ask submissions for the primary
        document, and fall back to the archive index — which covers filings
        older than the `recent` block and form types submissions omits.
        """
        if filename:
            return filename
        try:
            doc = await self.find_primary_doc(cik, accession)
            if doc:
                return self.derender(doc)
        except httpx.HTTPStatusError:
            pass
        try:
            items = await self.filing_index(cik, accession)
        except httpx.HTTPStatusError:
            return None
        return self.pick_primary(items, accession)

    @staticmethod
    def derender(filename: str) -> str:
        """Strip EDGAR's XSL rendering prefix to reach the underlying source.

        For ownership forms (144, 3, 4, 5) submissions reports primaryDocument
        as e.g. 'xsl144X01/primary_doc.xml' — a stylesheet-rendered HTML view
        of the XML that sits one directory up. Reading the rendering loses the
        structure; reading the source is the whole point.
        """
        head, sep, tail = filename.partition("/")
        if sep and head.lower().startswith("xsl"):
            return tail
        return filename

    @staticmethod
    def pick_primary(items: list[dict], accession: str) -> str | None:
        """Choose the substantive document from an archive listing."""
        names = [i.get("name", "") for i in items]
        candidates = [
            n
            for n in names
            if n
            and not n.endswith(_SCAFFOLD_SUFFIXES)
            and n != f"{accession}.txt"
        ]
        if not candidates:
            return None
        for preferred in ("primary_doc.xml", "primary-document.htm"):
            if preferred in candidates:
                return preferred
        sizes = {i.get("name"): int(i.get("size") or 0) for i in items}
        html = [n for n in candidates if n.endswith((".htm", ".html"))]
        pool = html or candidates
        return max(pool, key=lambda n: sizes.get(n, 0))

    @staticmethod
    def xml_to_dict(xml_text: str) -> Any:
        """Parse SEC XML into nested dicts, stripping namespaces.

        Repeated sibling tags collapse into a list, so multi-row structures
        (Form 144 Table II, Form 4 transactions) come back as arrays.
        """
        from xml.etree import ElementTree

        def convert(el) -> Any:
            children = list(el)
            if not children:
                return (el.text or "").strip()
            out: dict[str, Any] = {}
            for child in children:
                tag = child.tag.split("}")[-1]
                value = convert(child)
                if tag in out:
                    if not isinstance(out[tag], list):
                        out[tag] = [out[tag]]
                    out[tag].append(value)
                else:
                    out[tag] = value
            return out

        root = ElementTree.fromstring(xml_text.strip())
        return {root.tag.split("}")[-1]: convert(root)}

    @staticmethod
    def html_to_text(html: str) -> str:
        """Strip HTML/XHTML to readable text, breaking lines only at blocks.

        Inline-XBRL filings wrap individual words in their own <span>, so a
        blanket newline separator puts one word per line — which silently
        defeats every multi-word phrase search and mangles section headers.
        Newlines therefore come from block-level tags only; inline runs are
        joined with a space and collapsed.
        """
        import warnings
        from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

        warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["script", "style"]):
            tag.decompose()

        geometric = EdgarClient.geometric_text(soup)
        if geometric is not None:
            return geometric

        for cell in soup.find_all(_CELL_TAGS):
            cell.insert_after(" ")
        for block in soup.find_all(_BLOCK_TAGS):
            block.insert_after("\n")

        text = soup.get_text(separator=" ")
        text = _ZERO_WIDTH.sub("", text).replace("\xa0", " ")
        text = re.sub(r"[^\S\n]+", " ", text)
        text = re.sub(r" *\n *", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return EdgarClient.reflow(text)

    @staticmethod
    def geometric_text(soup) -> str | None:
        """Rebuild reading order from coordinates, or None if not that layout.

        Some filers submit a PDF converted to HTML: each page becomes a
        background image with every word laid over it as an absolutely
        positioned <div>. Such a document has no tables, paragraphs, or
        reading order in its markup — the DOM sequence does not follow the
        visual page, so ordinary extraction interleaves unrelated passages
        and shreds figures ("$197,228" arrives as separate 19/7/,/22/8 runs).

        The layout is fully described by the coordinates, so it is rebuilt
        from them: group by page, cluster by `top` into visual lines, order
        each line by `left`. Run text is concatenated VERBATIM because these
        filers carry word spacing inside the runs themselves ('Fundrise ',
        'Innovation ', 'Fund, ') — which also reassembles split numbers
        exactly, since their parts carry no trailing space. Geometry is used
        only to detect column gaps, where precision does not matter.
        """
        divs = soup.find_all("div")
        if len(divs) < _GEOMETRIC_MIN_RUNS:
            return None
        positioned = [d for d in divs if "position:absolute" in (d.get("style") or "")]
        if len(positioned) / len(divs) < _GEOMETRIC_MIN_RATIO:
            return None

        pages = [d for d in divs if "page-break-after" in (d.get("style") or "")]
        if not pages:
            pages = [soup]

        out: list[str] = []
        for page in pages:
            runs = EdgarClient._positioned_runs(page)
            if not runs:
                continue
            # Sort before clustering: DOM order is not reading order here.
            runs.sort(key=lambda r: (r[0], r[1]))
            lines: list[list[tuple]] = [[runs[0]]]
            for run in runs[1:]:
                tol = max(run[3], lines[-1][-1][3]) * _LINE_TOLERANCE_EMS
                if abs(run[0] - lines[-1][-1][0]) < tol:
                    lines[-1].append(run)
                else:
                    lines.append([run])
            rendered = [EdgarClient._render_line(ln) for ln in lines]
            out.extend(line for line in rendered if line.strip())
        if not out:
            return None
        return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()

    @staticmethod
    def _positioned_runs(page) -> list[tuple[float, float, str, float]]:
        """Collect (top, left, text, font_size) for each leaf text run."""
        runs = []
        for d in page.find_all("div"):
            style = d.get("style") or ""
            if "position:absolute" not in style or d.find("div"):
                continue
            text = _ZERO_WIDTH.sub("", d.get_text("", strip=False)).replace("\xa0", " ")
            if not text.strip():
                continue
            coords = {k: float(v) for k, v in _STYLE_COORD.findall(style)}
            if "top" not in coords or "left" not in coords:
                continue
            size = _STYLE_FONT_SIZE.search(style)
            runs.append((
                coords["top"],
                coords["left"],
                text,
                float(size.group(1)) if size else 160.0,
            ))
        return runs

    @staticmethod
    def _render_line(runs: list[tuple[float, float, str, float]]) -> str:
        """Order one visual line by x and mark column breaks."""
        runs.sort(key=lambda r: r[1])
        parts: list[str] = []
        prev_end: float | None = None
        for _top, left, text, size in runs:
            if prev_end is not None:
                gap = left - prev_end
                if gap > size * _COLUMN_GAP_EMS:
                    parts.append("  |  ")
                elif gap > size * _WORD_GAP_EMS:
                    # Separated runs that are not a column break: a word or
                    # symbol boundary the filer did not encode as a trailing
                    # space. Split figures sit at gap ~0 and stay joined.
                    parts.append(" ")
            parts.append(text)
            # Crude advance estimate — only ever compared against a multi-em
            # column threshold, never used to decide word spacing.
            prev_end = left + len(text.strip()) * size * 0.5
        return re.sub(r"[^\S\n]+", " ", "".join(parts)).strip()

    @staticmethod
    def reflow(text: str) -> str:
        """Rejoin text that arrived one word per line.

        Some filing agents emit each word as its own absolutely-positioned
        block element — a PDF-to-HTML artifact no tag-level rule can undo.
        The result is unreadable and unsearchable, so detect it by mean line
        length and rejoin, keeping blank lines as paragraph breaks.
        """
        lines = text.split("\n")
        if len(lines) < 200:
            return text
        mean = sum(len(line) for line in lines) / len(lines)
        if mean >= 15:
            return text
        return re.sub(r"(?<!\n)\n(?!\n)", " ", text)

    @staticmethod
    def find_excerpts(
        text: str, needle: str, window: int = 3000, max_hits: int = 10
    ) -> list[dict[str, Any]]:
        """Locate a phrase in a large document and return context windows.

        The only practical way to read a multi-megabyte N-CSR or prospectus,
        where a linear slice would need dozens of round trips.
        """
        # Match across any whitespace, so a phrase still hits when the filing's
        # HTML has broken it across lines or table cells.
        pattern = re.compile(
            r"\s+".join(re.escape(w) for w in needle.split()),
            re.IGNORECASE,
        )
        hits: list[dict[str, Any]] = []
        pos = 0
        while len(hits) < max_hits:
            m = pattern.search(text, pos)
            if not m:
                break
            start = max(0, m.start() - window // 2)
            excerpt = text[start : start + window]
            hits.append({
                "offset": m.start(),
                "excerpt": re.sub(r"\s+", " ", excerpt).strip(),
            })
            pos = max(m.end(), m.start() + window // 2)
        return hits

    def extract_snapshot(self, facts: dict) -> dict[str, Any]:
        """Extract key financial metrics from companyfacts."""
        us_gaap = facts.get("facts", {}).get("us-gaap", {})
        metrics: dict[str, Any] = {}
        for concept in KEY_CONCEPTS:
            if concept not in us_gaap:
                continue
            units = us_gaap[concept].get("units", {})
            for unit_name, datapoints in units.items():
                if not datapoints:
                    continue
                latest = max(datapoints, key=lambda d: d.get("end", ""))
                metrics[concept] = {
                    "value": latest["val"],
                    "end": latest.get("end"),
                    "fiscal_year": latest.get("fy"),
                    "period": latest.get("fp"),
                    "form": latest.get("form"),
                    "filed": latest.get("filed"),
                    "unit": unit_name,
                    "label": us_gaap[concept].get("label", concept),
                }
                break  # first unit type only
        return metrics

    def extract_concept_index(self, facts: dict) -> dict[str, Any]:
        """Build a compact index of all available concepts."""
        result: dict[str, Any] = {}
        for taxonomy, concepts in facts.get("facts", {}).items():
            names = sorted(concepts.keys())
            result[taxonomy] = {
                "count": len(names),
                "concepts": names,
            }
        return result

    def parse_filing_sections(self, html: str) -> dict[str, dict[str, str]]:
        """Parse 10-K/10-Q HTML into sections by Item number."""
        text = self.html_to_text(html)

        matches = list(ITEM_HEADER.finditer(text))
        if not matches:
            return {}

        sections: dict[str, dict[str, str]] = {}
        for i, m in enumerate(matches):
            item_num = m.group(1).upper()
            title = m.group(2).strip()
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            content = text[start:end].strip()

            # Skip ToC entries — real sections have substantial content
            if len(content) < 500:
                continue

            # Keep longest version (handles ToC reference + actual content)
            if item_num not in sections or len(content) > len(
                sections[item_num]["content"]
            ):
                sections[item_num] = {"title": title, "content": content}

        return sections

    @staticmethod
    def resolve_section_key(
        section: str,
        available_items: list[str] | None = None,
    ) -> str:
        """Resolve section name/alias to Item number.

        For aliases that differ between 10-K and 10-Q (e.g. 'mda' → Item 7
        in 10-K, Item 2 in 10-Q), uses available_items to pick the correct
        mapping. Falls back to the 10-K item if available_items is not provided.
        """
        clean = section.strip().lower()
        if clean in SECTION_ALIASES:
            alias = SECTION_ALIASES[clean]
            if isinstance(alias, tuple):
                tenk_item, tenq_item = alias
                if available_items is not None:
                    # Pick whichever item actually exists in this filing
                    if tenq_item in available_items and tenk_item not in available_items:
                        return tenq_item
                    return tenk_item
                return tenk_item
            return alias
        return section.strip().upper()
