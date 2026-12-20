"""Extract structured data from organization websites.

Pages are fetched through app.services.safe_fetch: https only, public addresses only, bounded in
size and time. Each page is then parsed once, in a worker thread, with the markup bounded
(_bounded_markup) and bs4's superlinear steps replaced (_TreeBuilder), so a hostile page can
neither hold the event loop nor cost more than a fraction of a second and tens of MB. For
ordinary pages the extracted fields are the same as before these limits existed
(tests/test_website_extraction.py compares them against the previous implementation).
"""

import asyncio
import re
from dataclasses import dataclass, field
from typing import Optional

from bs4 import BeautifulSoup
from bs4.builder import HTMLParserTreeBuilder
from bs4.builder._htmlparser import BeautifulSoupHTMLParser

from app.ratelimit import enforce
from app.services.html_charset import decode_html_bytes
from app.services.safe_fetch import FetchedPage, FetchError, fetch_page


@dataclass
class WebsiteData:
    """Extracted data from a website."""
    about: Optional[str] = None
    mission: Optional[str] = None
    mission_statements: list[str] = field(default_factory=list)
    vision: Optional[str] = None
    founded_year: Optional[int] = None
    title: Optional[str] = None
    description: Optional[str] = None
    raw_text: Optional[str] = None
    sectors: list[str] = field(default_factory=list)


# Maps each sector option to keywords that indicate an NGO works in it.
# Lists lean broad (real-world phrasing, not just formal sector names) since
# extracted site copy rarely uses the exact sector label.
SECTOR_KEYWORDS: dict[str, list[str]] = {
    "Agriculture": [
        "agriculture", "farmer", "farming", "crop", "agri-", "agribusiness",
        "smallholder", "irrigation", "seed", "harvest", "livestock", "agronomy",
    ],
    "Arts & Culture": [
        "arts & culture", "art and culture", "heritage arts", "cultural heritage",
        "performing arts", "handicraft", "museum", "artisan", "folk art", "theatre", "theater",
    ],
    "Disability": [
        "disability", "disabilities", "differently abled", "special needs",
        "inclusive education", "persons with disabilities", "accessib", "wheelchair", "visually impaired",
    ],
    "Disaster Relief": [
        "disaster relief", "disaster response", "humanitarian aid", "humanitarian",
        "flood relief", "earthquake relief", "emergency relief", "emergency response",
        "conflict", "war", "crisis", "displaced", "refugee", "evacuation",
    ],
    "Education": [
        "education", "school", "literacy", "learning center", "learning centre",
        "vocational training", "scholarship", "classroom", "student", "teacher", "curriculum",
    ],
    "Environment": [
        "environment", "climate", "conservation", "biodiversity", "reforestation",
        "sustainability", "wildlife", "deforestation", "renewable energy", "carbon", "ecosystem",
    ],
    "Food Security": [
        "food security", "malnutrition", "hunger", "nutrition", "food bank",
        "famine", "food assistance", "access to food", "meals", "food aid", "malnourished",
    ],
    "Gender Equality": [
        "gender equality", "women empowerment", "women's rights", "girl child",
        "gender-based violence", "gender equity", "women and girls", "female empowerment",
    ],
    "Health": [
        "health", "healthcare", "medical", "clinic", "hospital", "wellbeing",
        "telemedicine", "disease", "vaccination", "mental health", "maternal health", "patient",
    ],
    "Heritage": [
        "heritage", "monument", "historic preservation", "cultural heritage site",
        "historical site", "archaeological", "heritage conservation",
    ],
    "Livelihoods": [
        "livelihood", "income generation", "skill development", "self-help group",
        "microfinance", "employment", "job training", "entrepreneurship", "economic empowerment",
    ],
    "Rural Infrastructure": [
        "rural infrastructure", "rural development", "road connectivity",
        "electrification", "rural communities", "last mile", "village development",
    ],
    "Sanitation": [
        "sanitation", "hygiene", "toilet", "open defecation", "swachh", "handwashing",
    ],
    "Water": [
        "water", "clean water", "drinking water", "well", "borewell",
        "water scarcity", "water access", "safe water", "wash program",
    ],
}


# Word-boundary match (with an optional trailing "s" for simple plurals like "livelihoods") so
# short keywords (e.g. "water", "well") don't fire on unrelated words like "watermark" or
# "wellness". One alternation per sector matches wherever any of its keywords would, in one pass
# over the text instead of one per keyword.
_SECTOR_PATTERNS: dict[str, re.Pattern] = {
    sector: re.compile(r"\b(?:" + "|".join(re.escape(kw) for kw in keywords) + r")s?\b")
    for sector, keywords in SECTOR_KEYWORDS.items()
}


def _extract_sectors(text: str) -> list[str]:
    """Infer which sectors an NGO works in based on keyword matches in the page text."""
    text_lower = text.lower()
    return [sector for sector, pattern in _SECTOR_PATTERNS.items() if pattern.search(text_lower)]


def _extract_year(text: str) -> Optional[int]:
    """Extract founded/established year from text."""
    # Look for patterns like "established 2015", "founded in 2010", "since 1995"
    patterns = [
        r"established\s+in\s+(\d{4})",
        r"established\s+(\d{4})",
        r"founded\s+in\s+(\d{4})",
        r"founded\s+(\d{4})",
        r"since\s+(\d{4})",
        r"since\s+(\d{4})",
    ]

    text_lower = text.lower()
    for pattern in patterns:
        match = re.search(pattern, text_lower)
        if match:
            year = int(match.group(1))
            if 1800 <= year <= 2100:
                return year
    return None


# Limits on what reaches the HTML parser. Ordinary pages are far below all three, so they parse
# exactly as before; tests/test_website_extraction.py measures the hostile cases.
#
# Every tag becomes a Python object, so markup is cut before its MAX_TAGS-th "<".
MAX_TAGS = 20_000
# html.parser matches a tag's attributes and the whitespace between them with repeated regex
# groups, and the regex engine keeps state for every repetition until the match ends: a single
# 512 KB tag of " x" attributes, or of spaces, costs 80-150 MB while it is matched. So runs of
# the separator characters longer than MAX_SEPARATOR_RUN are shortened (a newline is kept if
# the run had one), and a "<" that would open a tag of more than MAX_TAG_ATTRIBUTES attributes
# is written as "&lt;", so the parser reads that stretch as text.
MAX_SEPARATOR_RUN = 1024
MAX_TAG_ATTRIBUTES = 128

_LONG_SEPARATOR_RUN = re.compile(
    # The lookbehind starts each attempt only at the beginning of a run, so this is one pass.
    r"(?<![\t\n\r\f /])[\t\n\r\f /]{%d,}" % (MAX_SEPARATOR_RUN + 1)
)
# html.parser's `locatetagend` (Python 3.11.13+), with the attribute group bounded. Up to that
# bound it matches exactly what the parser's own pattern matches from the same position.
_TAG_ATTRIBUTES = re.compile(
    r"""
  ([a-zA-Z][^\t\n\r\f />]*)         # tag name
  [\t\n\r\f /]*                     # optional whitespace before attribute name
  (?:(?<=['"\t\n\r\f /])[^\t\n\r\f />][^\t\n\r\f /=>]*  # attribute name
    (?:[\t\n\r\f ]*=[\t\n\r\f ]*    # value indicator
      (?:'[^']*'                    # LITA-enclosed value
        |"[^"]*"                    # LIT-enclosed value
        |(?!['"])[^>\t\n\r\f ]*     # bare value
       )
     )?
    [\t\n\r\f /]*                   # possibly followed by a space
   ){0,%d}
"""
    % MAX_TAG_ATTRIBUTES,
    re.VERBOSE,
)
# Where the pattern above stopped, could one more attribute start? (Once its first character
# matches, an attribute always completes, so this means "more than the bound".)
_ATTRIBUTE_START = re.compile(r"""(?<=['"\t\n\r\f /])[^\t\n\r\f />]""")
_ASCII_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")

# One per-user budget shared by every route that fetches a user-supplied URL.
WEBSITE_FETCH_BUCKET = "website_fetch"
WEBSITE_FETCH_LIMIT = 10
WEBSITE_FETCH_WINDOW_SECONDS = 60


def limit_website_fetches(user_id: str) -> None:
    """Count one website fetch for this user; 429 once the budget for the window is used."""
    enforce(WEBSITE_FETCH_BUCKET, user_id, WEBSITE_FETCH_LIMIT, WEBSITE_FETCH_WINDOW_SECONDS)


def _shorten_separator_run(match: re.Match) -> str:
    run = match.group()
    kept = run[:MAX_SEPARATOR_RUN]
    if "\n" in run and "\n" not in kept:
        kept = kept[:-1] + "\n"  # text is later split into lines; keep the line break
    return kept


def _bounded_markup(markup: str) -> str:
    """The markup the parser gets: at most MAX_TAGS tags, no tag over the attribute bound, no
    separator run over MAX_SEPARATOR_RUN. Linear in the input; ordinary pages come back as is.
    """
    pos = -1
    for _ in range(MAX_TAGS):
        pos = markup.find("<", pos + 1)
        if pos == -1:
            break
    else:
        markup = markup[:pos]

    markup = _LONG_SEPARATOR_RUN.sub(_shorten_separator_run, markup)

    # Check every "<" that could open a start or end tag, whatever the parser's state there:
    # nothing is skipped, so no guess about comments or scripts can hide a tag from the check.
    # Rewriting "<" as "&lt;" changes no other position's attribute count ("&lt;" has no
    # separator, quote, "=" or ">"), so one pass is enough.
    parts: list[str] = []
    copied = 0
    n = len(markup)
    i = markup.find("<")
    while i != -1:
        k = i + 2 if markup.startswith("/", i + 1) else i + 1
        if k < n and markup[k] in _ASCII_LETTERS:
            match = _TAG_ATTRIBUTES.match(markup, k)
            end = match.end()
            if _ATTRIBUTE_START.match(markup, end):
                # Too many attributes. Every "<" up to where counting stopped becomes text, so
                # overlapping candidates inside this stretch are not counted again.
                parts.append(markup[copied:i])
                parts.append(markup[i:end].replace("<", "&lt;"))
                copied = end
                i = markup.find("<", end)
                continue
            # A "<" inside this tag name (as in "<a<b<c") opens a tag name that ends at the
            # same place, so it has exactly this attribute count: skip to the name's end
            # rather than rescanning a long name once per "<" in it.
            i = markup.find("<", match.end(1))
            continue
        i = markup.find("<", i + 1)
    if not parts:
        return markup
    parts.append(markup[copied:])
    return "".join(parts)


class _VoidTagTally:
    """A multiset of tag names with the list operations BeautifulSoupHTMLParser uses.

    bs4 records every void element (<br>, <img>, ...) in a list and checks each end tag
    against it with `in` and `remove`, which is quadratic: 10,000 <br> then 10,000 end tags
    take 0.6 s. The list holds only equal strings and order is never read, so counting gives
    the same answers in constant time.
    """

    __slots__ = ("_counts",)

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def __contains__(self, tag: object) -> bool:
        return tag in self._counts

    def append(self, tag: str) -> None:
        self._counts[tag] = self._counts.get(tag, 0) + 1

    def remove(self, tag: str) -> None:
        left = self._counts[tag] - 1
        if left:
            self._counts[tag] = left
        else:
            del self._counts[tag]


class _HTMLParser(BeautifulSoupHTMLParser):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.already_closed_empty_element = _VoidTagTally()


class _TreeBuilder(HTMLParserTreeBuilder):
    """bs4's html.parser builder without its two superlinear steps on hostile markup."""

    def set_up_substitutions(self, tag) -> bool:
        # bs4 wraps <meta> charset and content values so it can rewrite them when the tree is
        # written back out as a document, which never happens here. Building the content
        # wrapper runs a regex that is quadratic in the attribute value (64 KB: 2.9 s).
        return False

    def feed(self, markup, _parser_class=_HTMLParser) -> None:
        super().feed(markup, _parser_class=_parser_class)


def _parse(markup: str) -> BeautifulSoup:
    # The builder class, not an instance: bs4 makes a fresh builder for each parse.
    return BeautifulSoup(_bounded_markup(markup), builder=_TreeBuilder)


def _extract_section(text: str, keywords: list[str], min_length: int = 50) -> Optional[str]:
    """Extract a text section containing keywords.

    `text` is the page text joined with spaces, after scripts, styles, nav and footer are
    removed. Lines are the newlines that survive inside text nodes.
    """
    lines = [line.strip() for line in text.split("\n") if line.strip()]

    # Look for sections with keywords
    for i, line in enumerate(lines):
        line_lower = line.lower()
        if any(kw in line_lower for kw in keywords):
            # Collect this line and next few lines as context
            section = " ".join(lines[i:min(i+5, len(lines))])
            if len(section) >= min_length:
                return section[:500]  # Limit to 500 chars

    return None


def _extract_mission_statements(text: str) -> list[str]:
    """Extract potential mission statements from the page.

    `text` is the page text joined with newlines, after scripts, styles, nav and footer are
    removed. Looks for sentences that:
    - Start with "We" or "Our"
    - Contain action words (support, help, provide, enable, etc.)
    - Are 15-150 characters (reasonable mission length)
    """
    # Split into sentences
    sentences = [s.strip() for s in re.split(r'[.!?]\s+', text) if s.strip()]

    mission_keywords = [
        "support", "help", "provide", "enable", "empower", "transform",
        "develop", "improve", "strengthen", "build", "create", "ensure",
        "promote", "advance", "foster", "facilitate", "deliver", "expand",
        "implement", "achieve", "address", "combat", "reduce", "increase"
    ]

    missions: list[str] = []
    for sentence in sentences:
        # Look for mission-like sentences
        if (sentence.lower().startswith(("we ", "our ", "to ")) and
            any(kw in sentence.lower() for kw in mission_keywords) and
            15 < len(sentence) < 150):
            cleaned = _clean_text(sentence)
            if cleaned and cleaned not in missions:
                missions.append(cleaned)
                if len(missions) == 5:  # only the first five are returned
                    break

    return missions


def _clean_text(text: str) -> str:
    """Clean extracted text."""
    # Remove extra whitespace
    text = re.sub(r"\s+", " ", text).strip()
    # Remove common junk
    text = re.sub(r"javascript:|onclick:|href=", "", text)
    return text[:1000]  # Max 1000 chars


def extract_from_html(html: str) -> Optional[WebsiteData]:
    """Extract WebsiteData from a page's markup, parsing it once. None if it cannot be parsed.

    CPU-bound: call it from a worker thread, not the event loop.
    """
    try:
        soup = _parse(html)

        # Extract title/org name
        title = None
        if soup.title:
            title = soup.title.string
        if not title:
            h1 = soup.find("h1")
            if h1:
                title = h1.get_text(strip=True)
        if title is not None:
            title = str(title)  # a plain str, not a node that keeps the whole tree alive

        # Extract meta description
        meta_desc = None
        meta_tag = soup.find("meta", attrs={"name": "description"})
        if meta_tag and meta_tag.get("content"):
            meta_desc = meta_tag.get("content")

        # Page text without scripts, styles, navigation and footer. The sections below used to
        # re-parse the page for each lookup; they now share these two renderings of one tree.
        for script in soup(["script", "style", "nav", "footer"]):
            script.decompose()
        page_text = soup.get_text(separator=" ", strip=True)
        page_lines = soup.get_text(separator="\n", strip=True)
        del soup

        full_text = _clean_text(page_text)

        # Extract founded year
        founded_year = _extract_year(full_text)

        # Extract mission
        mission = _extract_section(
            page_text,
            ["mission", "core mission", "our mission"],
            min_length=40
        )
        if mission:
            mission = _clean_text(mission)

        # Extract vision
        vision = _extract_section(
            page_text,
            ["vision", "our vision", "long-term vision"],
            min_length=40
        )
        if vision:
            vision = _clean_text(vision)

        # Extract about
        about = _extract_section(
            page_text,
            ["about", "about us", "who we are", "we are", "our story"],
            min_length=50
        )
        if about:
            about = _clean_text(about)

        # Fallback: use meta description
        if not about and meta_desc:
            about = _clean_text(meta_desc)

        # Extract multiple mission statements
        mission_statements = _extract_mission_statements(page_lines)

        # Infer sectors from the combined extracted text
        sector_source = " ".join(
            filter(None, [full_text, mission, vision, about, meta_desc])
        )
        sectors = _extract_sectors(sector_source)

        return WebsiteData(
            about=about,
            mission=mission,
            mission_statements=mission_statements,
            vision=vision,
            founded_year=founded_year,
            title=title,
            description=meta_desc,
            raw_text=full_text[:2000],
            sectors=sectors,
        )

    except Exception:
        # Parse error - return None
        return None


def _extract_from_page(page: FetchedPage) -> Optional[WebsiteData]:
    try:
        return extract_from_html(page.text())
    except Exception:
        return None


async def fetch_website(url: str) -> Optional[WebsiteData]:
    """Fetch and extract data from a website.

    Args:
        url: Full https:// URL to the website

    Returns:
        WebsiteData with extracted fields, or None if the URL is refused, the fetch fails or
        the page cannot be parsed. The reason is deliberately not returned.
    """
    if not url or not url.startswith("https://"):
        return None

    try:
        page = await fetch_page(url)
    except FetchError:
        return None

    return await asyncio.to_thread(_extract_from_page, page)


def about_context_from_html(markup: str) -> str:
    """The website text that generate-about puts in its prompt: meta description, then text.

    CPU-bound: call it from a worker thread, not the event loop.
    """
    soup = _parse(markup)
    content = ""

    # Extract meta description
    meta_desc = soup.find("meta", attrs={"name": "description"})
    if meta_desc:
        content += "Meta description: " + meta_desc.get("content", "") + "\n"

    # Extract all text, limit to first 2000 chars
    text = soup.get_text(separator=" ", strip=True)
    content += text[:2000]
    return content


def _about_context_from_bytes(content: bytes) -> str:
    try:
        # Decoded the way BeautifulSoup decodes bytes, so a charset declared only in a
        # <meta> tag is honoured (see app.services.html_charset for why not by bs4 itself).
        return about_context_from_html(decode_html_bytes(content))
    except Exception:
        return ""


async def read_website_for_about(url: str) -> str:
    """Fetch url for generate-about. Returns its about_context_from_html, or "" on any failure."""
    try:
        page = await fetch_page(url)
    except FetchError:
        return ""
    if page.status_code != 200:
        return ""
    return await asyncio.to_thread(_about_context_from_bytes, page.content)
