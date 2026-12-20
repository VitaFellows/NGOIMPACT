"""Website extraction: same output as before for ordinary pages, bounded cost for hostile ones.

The pre-change implementation is copied below verbatim (it parsed each page five times and had
no limits) and every realistic page must extract to exactly the same fields with both.
"""

import random
import re
import time
import tracemalloc
import warnings
from dataclasses import asdict
from typing import Optional

import pytest
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from bs4.dammit import EncodingDetector

from app.services import website_extractor as extractor
from app.services.html_charset import decode_html_bytes, find_declared_encoding
from app.services.safe_fetch import MAX_BODY_BYTES
from app.services.website_extractor import SECTOR_KEYWORDS, WebsiteData, extract_from_html

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)


# ------------------------------------------------ the previous implementation, for reference


def _legacy_extract_sectors(text: str) -> list[str]:
    text_lower = text.lower()
    matches = []
    for sector, keywords in SECTOR_KEYWORDS.items():
        for kw in keywords:
            pattern = r"\b" + re.escape(kw) + r"s?\b"
            if re.search(pattern, text_lower):
                matches.append(sector)
                break
    return matches


def _legacy_extract_year(text: str) -> Optional[int]:
    patterns = [
        r"established\s+in\s+(\d{4})", r"established\s+(\d{4})", r"founded\s+in\s+(\d{4})",
        r"founded\s+(\d{4})", r"since\s+(\d{4})", r"since\s+(\d{4})",
    ]
    text_lower = text.lower()
    for pattern in patterns:
        match = re.search(pattern, text_lower)
        if match:
            year = int(match.group(1))
            if 1800 <= year <= 2100:
                return year
    return None


def _legacy_extract_section(html: str, keywords: list[str], min_length: int = 50) -> Optional[str]:
    soup = BeautifulSoup(html, "html.parser")
    for script in soup(["script", "style", "nav", "footer"]):
        script.decompose()
    text = soup.get_text(separator=" ", strip=True)
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    for i, line in enumerate(lines):
        line_lower = line.lower()
        if any(kw in line_lower for kw in keywords):
            section = " ".join(lines[i:min(i+5, len(lines))])
            if len(section) >= min_length:
                return section[:500]
    return None


def _legacy_extract_mission_statements(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    for script in soup(["script", "style", "nav", "footer"]):
        script.decompose()
    text = soup.get_text(separator="\n", strip=True)
    sentences = [s.strip() for s in re.split(r'[.!?]\s+', text) if s.strip()]
    mission_keywords = [
        "support", "help", "provide", "enable", "empower", "transform",
        "develop", "improve", "strengthen", "build", "create", "ensure",
        "promote", "advance", "foster", "facilitate", "deliver", "expand",
        "implement", "achieve", "address", "combat", "reduce", "increase"
    ]
    missions = []
    for sentence in sentences:
        if (sentence.lower().startswith(("we ", "our ", "to ")) and
            any(kw in sentence.lower() for kw in mission_keywords) and
            15 < len(sentence) < 150):
            cleaned = _legacy_clean_text(sentence)
            if cleaned and cleaned not in missions:
                missions.append(cleaned)
    return missions[:5]


def _legacy_clean_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"javascript:|onclick:|href=", "", text)
    return text[:1000]


def legacy_extract(html: str) -> Optional[WebsiteData]:
    """The old fetch_website after `html = response.text`."""
    try:
        soup = BeautifulSoup(html, "html.parser")
        title = None
        if soup.title:
            title = soup.title.string
        if not title:
            h1 = soup.find("h1")
            if h1:
                title = h1.get_text(strip=True)
        meta_desc = None
        meta_tag = soup.find("meta", attrs={"name": "description"})
        if meta_tag and meta_tag.get("content"):
            meta_desc = meta_tag.get("content")
        for script in soup(["script", "style", "nav", "footer"]):
            script.decompose()
        full_text = soup.get_text(separator=" ", strip=True)
        full_text = _legacy_clean_text(full_text)
        founded_year = _legacy_extract_year(full_text)
        mission = _legacy_extract_section(html, ["mission", "core mission", "our mission"], min_length=40)
        if mission:
            mission = _legacy_clean_text(mission)
        vision = _legacy_extract_section(html, ["vision", "our vision", "long-term vision"], min_length=40)
        if vision:
            vision = _legacy_clean_text(vision)
        about = _legacy_extract_section(
            html, ["about", "about us", "who we are", "we are", "our story"], min_length=50
        )
        if about:
            about = _legacy_clean_text(about)
        if not about and meta_desc:
            about = _legacy_clean_text(meta_desc)
        mission_statements = _legacy_extract_mission_statements(html)
        sector_source = " ".join(filter(None, [full_text, mission, vision, about, meta_desc]))
        sectors = _legacy_extract_sectors(sector_source)
        return WebsiteData(
            about=about, mission=mission, mission_statements=mission_statements, vision=vision,
            founded_year=founded_year, title=title, description=meta_desc, raw_text=full_text[:2000],
            sectors=sectors,
        )
    except Exception:
        return None


def legacy_about_context(content: bytes) -> str:
    """The old generate_about after a 200 response: bytes straight into BeautifulSoup."""
    website_content = ""
    soup = BeautifulSoup(content, "html.parser")
    meta_desc = soup.find("meta", attrs={"name": "description"})
    if meta_desc:
        website_content += "Meta description: " + meta_desc.get("content", "") + "\n"
    text = soup.get_text(separator=" ", strip=True)
    website_content += text[:2000]
    return website_content


# ------------------------------------------------------------------------ realistic pages

WORDPRESS_HOME = """<!DOCTYPE html>
<html lang="en-US">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Shanti Water Trust &#8211; Clean water for every village</title>
<meta name="description" content="Shanti Water Trust restores borewells and builds sanitation for rural schools in Karnataka.">
<link rel='stylesheet' id='theme-css' href='https://shanti.example.org/wp-content/themes/x/style.css?ver=6.4' media='all' />
<style id='global-styles-inline-css'>
body{--wp--preset--color--black: #000000;--wp--preset--font-size--small: 13px;}
.has-black-color{color: var(--wp--preset--color--black) !important;}
</style>
<script type="text/javascript">
window._wpemojiSettings = {"baseUrl":"https:\\/\\/s.w.org\\/images\\/core\\/emoji\\/14.0.0\\/72x72\\/","ext":".png"};
!function(i,n){var o,s,e;function c(e){try{var t={supportTests:e,timestamp:(new Date).valueOf()};}catch(e){}}}(window,document);
for (var i=0;i<menu.length;i++) { menu[i].hidden = false; }
</script>
</head>
<body class="home page-template-default page page-id-7 wp-embed-responsive">
<a class="skip-link screen-reader-text" href="#content">Skip to content</a>
<header id="masthead" class="site-header">
  <nav id="site-navigation" class="main-navigation" aria-label="Primary">
    <ul id="primary-menu" class="menu">
      <li class="menu-item"><a href="/">Home</a></li>
      <li class="menu-item"><a href="/about-us/">About Us</a></li>
      <li class="menu-item"><a href="/our-work/">Our Work</a></li>
      <li class="menu-item"><a href="/donate/">Donate</a></li>
    </ul>
  </nav>
</header>
<main id="content">
  <section class="hero">
    <h1>Clean water, close to home</h1>
    <p>Every child deserves safe drinking water within walking distance of home and school.</p>
  </section>
  <section id="about-us">
    <h2>About us</h2>
    <p>Shanti Water Trust was founded in 2009 by a group of engineers and teachers from Tumakuru.
    We are a registered charitable trust working with 140 villages to restore failed borewells,
    build rainwater harvesting and run hygiene programmes in government schools.</p>
  </section>
  <section id="mission">
    <h2>Our mission</h2>
    <p>Our mission is to ensure that every child in rural Karnataka has safe drinking water and a
    working toilet at school. We help communities maintain what we build together.</p>
  </section>
  <section id="vision">
    <h2>Our vision</h2>
    <p>Our vision is a Karnataka where no family walks more than a kilometre for water.</p>
  </section>
  <section class="programmes">
    <div class="wp-block-columns">
      <div class="wp-block-column"><h3>Borewell revival</h3><p>We support village water committees to repair and recharge borewells.</p></div>
      <div class="wp-block-column"><h3>School WASH</h3><p>We build toilets and handwashing stations and train student hygiene clubs.</p></div>
      <div class="wp-block-column"><h3>Livelihoods</h3><p>We provide skill development for women's self-help groups that run water kiosks.</p></div>
    </div>
  </section>
</main>
<footer id="colophon" class="site-footer">
  <p>&copy; 2024 Shanti Water Trust. Registered under the Indian Trusts Act. 80G certified.</p>
  <nav><a href="/privacy-policy/">Privacy Policy</a></nav>
</footer>
<script src="https://shanti.example.org/wp-includes/js/jquery/jquery.min.js?ver=3.7.1" id="jquery-core-js"></script>
</body>
</html>
"""

NO_TITLE_H1 = """<html><head><meta name="viewport" content="width=device-width"></head>
<body>
<div class="container">
<h1>Akshara Learning Foundation</h1>
<p>We empower first-generation learners in Odisha. Our teachers deliver bridge courses in 60 schools.
To reduce dropout rates, we provide scholarships and mentoring. We help girls stay in school through grade 12!
Since 2015 our community libraries have lent 200,000 books.</p>
<p>Our story began with one classroom in Koraput.</p>
</div>
</body></html>
"""

META_ONLY = """<!doctype html><html><head><title>Green Hands</title>
<meta name="description" content="Green Hands plants native trees with farmer collectives and restores watersheds in the Western Ghats.">
</head><body><div id="root"></div><script>window.__APP__={"route":"/"}</script></body></html>
"""

PRE_AND_BREAKS = """<html><head><title>Seva Health Collective</title></head><body>
<article>
<h2>Who we are</h2>
<p>Seva Health Collective runs mobile clinics
across tribal districts of Jharkhand,
with nurses trained in maternal health.</p>
<pre>
Founded in 1998
Registered society
</pre>
<p>Our mission<br>
Healthcare that reaches the last village, every week, in every season.</p>
<p>Vision: a district where no mother dies of a preventable cause during childbirth or after it.</p>
</article>
</body></html>
"""

MULTILINGUAL = """<html lang="hi"><head><meta charset="utf-8"><title>जल सेवा संस्थान — Jal Seva Sansthan</title>
<meta name="description" content="ग्रामीण राजस्थान में स्वच्छ पेयजल &amp; sanitation for 300 villages.">
</head><body>
<h1>जल सेवा संस्थान</h1>
<p>हम 2001 से राजस्थान के गाँवों में काम कर रहे हैं। About us: we are a Jaipur-based NGO &amp; trust.</p>
<p>Our mission is to bring clean drinking water &amp; toilets to every household in the Thar desert region.</p>
<p>We help families build tankas &mdash; traditional rainwater cisterns &mdash; that last for decades.</p>
</body></html>
"""

TABLE_LAYOUT = """<HTML><HEAD><TITLE>Prerana Disability Trust</TITLE>
<META NAME="description" CONTENT="Inclusive education and assistive devices for children with disabilities.">
</HEAD><BODY BGCOLOR="#ffffff">
<TABLE WIDTH=800><TR><TD><IMG SRC="logo.gif" ALT="Prerana"></TD></TR>
<TR><TD><FONT FACE="Arial"><B>About Prerana</B><BR>
Prerana was established in 1994 to support children with special needs in Pune and nearby districts.
We provide wheelchairs, hearing aids and inclusive education training for teachers.</FONT></TD></TR>
<TR><TD>Our Mission: to enable every child with a disability to learn alongside their peers in a regular school.</TD></TR>
</TABLE></BODY></HTML>
"""


def _large_page() -> str:
    """About 300 KB, with the inline CSS and JS of a page-builder site, under every limit."""
    css = "\n".join(f".c{i}{{margin:{i}px;padding:{i % 7}px}}" for i in range(4000))
    js = "\n".join(f"window.__d{i}={{a:{i},b:'x{i}'}};" for i in range(2500))
    cards = "".join(
        f'<div class="card" data-id="{i}"><h3>Programme {i}</h3><p>We support {i * 10} families with clean '
        f"drinking water and sanitation. Our volunteers help schools build toilets.</p></div>"
        for i in range(400)
    )
    return (
        f'<html><head><meta charset="utf-8"><title>Big NGO</title><style>{css}</style>'
        f"<script>{js}</script></head><body><nav>{'<a href=/x>x</a>' * 200}</nav>"
        f"<section><h2>About us</h2><p>Big NGO was founded in 2005 and works in 12 states with 300 staff "
        f"across health, education and livelihoods.</p></section>{cards}"
        f"<footer>Contact us</footer></body></html>"
    )


REALISTIC_PAGES = {
    "wordpress_home": WORDPRESS_HOME,
    "no_title_h1": NO_TITLE_H1,
    "meta_only": META_ONLY,
    "pre_and_breaks": PRE_AND_BREAKS,
    "multilingual": MULTILINGUAL,
    "table_layout": TABLE_LAYOUT,
    "large_page": _large_page(),
}


@pytest.mark.parametrize("name", sorted(REALISTIC_PAGES))
def test_extraction_matches_the_previous_implementation(name):
    page = REALISTIC_PAGES[name]
    before = legacy_extract(page)
    after = extract_from_html(page)
    assert before is not None and after is not None
    assert asdict(after) == asdict(before)


@pytest.mark.parametrize("name", sorted(REALISTIC_PAGES))
def test_realistic_pages_reach_the_parser_unchanged(name):
    page = REALISTIC_PAGES[name]
    assert len(page.encode()) < MAX_BODY_BYTES
    assert extractor._bounded_markup(page) == page


def test_the_realistic_pages_exercise_every_field():
    found = {field: False for field in asdict(WebsiteData())}
    for page in REALISTIC_PAGES.values():
        for field, value in asdict(extract_from_html(page)).items():
            found[field] = found[field] or bool(value)
    assert all(found.values()), found


ENCODED_PAGES = {
    "utf8_meta": WORDPRESS_HOME.encode("utf-8"),
    "utf8_undeclared": NO_TITLE_H1.encode("utf-8"),
    "multilingual_utf8": MULTILINGUAL.encode("utf-8"),
    "cp1252_http_equiv": (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=windows-1252">'
        "<title>Caf\u00e9 \u201cSeva\u201d</title></head><body><p>We help \u2013 since 1990.</p></body></html>"
    ).encode("cp1252"),
    "latin1_undeclared": "<p>Associa\u00e7\u00e3o Esperan\u00e7a</p>".encode("latin-1"),
    "shift_jis_meta": '<meta charset="shift_jis"><title>\u6c34\u306e\u4f1a</title><p>\u304d\u308c\u3044\u306a\u6c34</p>'.encode("shift_jis"),
    "koi8r_meta": '<meta charset="koi8-r"><p>\u0427\u0438\u0441\u0442\u0430\u044f \u0432\u043e\u0434\u0430</p>'.encode("koi8-r"),
    "xml_declaration": '<?xml version="1.0" encoding="ISO-8859-1"?><html><p>Fran\u00e7ais</p></html>'.encode("latin-1"),
    "utf16_bom": '<html><p>\u091c\u0932 \u0938\u0947\u0935\u093e</p></html>'.encode("utf-16"),
    "utf8_bom": b"\xef\xbb\xbf<p>caf\xc3\xa9</p>",
    "unknown_declared": b'<meta charset="x-no-such"><p>caf\xc3\xa9</p>',
    "macintosh_alias": '<meta charset="macintosh"><p>caf\u00e9</p>'.encode("mac-roman"),
    "broken_utf8": b'<meta name="description" content="ok \xff bad"><p>text \xfe here</p>',
}


@pytest.mark.parametrize("name", sorted(ENCODED_PAGES))
def test_generate_about_context_matches_handing_bytes_to_beautifulsoup(name):
    content = ENCODED_PAGES[name]
    assert extractor._about_context_from_bytes(content) == legacy_about_context(content)


def test_declared_charset_scanner_agrees_with_beautifulsoup():
    """Random token soups, plus padding around bs4's 1024-byte and 2048-byte/5% windows."""
    tokens = [
        b"<", b"<?", b"?>", b"?", b">", b"meta", b"META", b" ", b"\t", b"\n", b"\r", b"\x0b", b"\x0c",
        b"charset", b"CharSet", b"=", b"'", b'"', b";", b"/", b"encoding=", b"utf-8", b"x", b"\xe9",
        b"<meta charset=", b"<?xml", b"-", b"<meta", b"content=", b"text/html",
    ]
    rng = random.Random(20261220)
    for _ in range(4000):
        data = b"".join(rng.choice(tokens) for _ in range(rng.randint(0, 24)))
        if rng.random() < 0.1:
            filler = b"y" * rng.choice([1000, 1030, 2040, 2050, 41000, 60000])
            data = rng.choice([filler + data, data + filler, data[:3] + filler + data[3:]])
        assert find_declared_encoding(data) == EncodingDetector.find_declared_encoding(data, is_html=True), data


def test_slow_codecs_are_never_used_for_decoding():
    started = time.perf_counter()
    text = decode_html_bytes(b'<meta charset="punycode"><p>' + b"a" * 400_000 + b"</p>")
    assert time.perf_counter() - started < 1.0
    assert text.endswith("</p>")


def test_sector_patterns_match_the_per_keyword_search():
    rng = random.Random(7)
    words = [kw for kws in SECTOR_KEYWORDS.values() for kw in kws]
    words += ["watermark", "wellness", "agri-business", "schools", "farmers'", "health-care", "WAR", "x"]
    for _ in range(500):
        text = " ".join(rng.choice(words) + rng.choice(["", "s", "ed", "-", ".", ","]) for _ in range(rng.randint(0, 8)))
        assert extractor._extract_sectors(text) == _legacy_extract_sectors(text), text


# -------------------------------------------------------------------------- hostile pages


def _fill(unit: str, prefix: str = "", suffix: str = "") -> str:
    return prefix + unit * ((MAX_BODY_BYTES - len(prefix) - len(suffix)) // len(unit)) + suffix


HOSTILE_PAGES = {
    "nested_tags": _fill("<b>"),
    "void_tags": _fill("<br>"),
    "deep_divs_with_text": _fill("<div>a"),
    "attributes_in_one_tag": _fill(" x", "<a", ">"),
    "distinct_attributes": "<a" + "".join(f" a{i}=1" for i in range(70_000)) + ">",
    "unclosed_tag_attributes": _fill(" x", "<a"),
    "end_tag_attributes": _fill(" x", "</a", ">"),
    "attributes_behind_quoted_gt": _fill(' x x x x x x x x z=">"', "<a", ">"),
    "whitespace_in_tag": _fill(" ", "<a", ">"),
    "whitespace_text": _fill(" \n\t", "<p>", "</p>"),
    "separator_runs_below_limit": _fill(" " * 1024 + "x", "<p>", "</p>"),
    "overlapping_tag_starts": _fill("<b "),
    "overlapping_groups": _fill("<b " * 127 + ">"),
    "many_small_tags_with_attributes": _fill("<i a b c d e f g h i j k l m>"),
    "long_tag_names": _fill("<metacharset="),
    "distinct_mission_sentences": "<p>" + "".join(f"We help {i:07d} people. " for i in range(20_000)) + "</p>",
    "huge_meta_description": _fill("water well ", '<meta name="description" content="', '">'),
    "entities": _fill("&amp;", "<p>", "</p>"),
    "comments": _fill("<!---->"),
    "class_tokens": _fill("c ", '<a class="', '">x</a>'),
    # Each "\n\u3000" is 4 bytes of UTF-8, so this is 512 KB on the wire.
    "meta_content_type_value": '<meta http-equiv="Content-Type" content="'
    + "\n\u3000" * ((MAX_BODY_BYTES - 64) // 4)
    + '">',
    "void_tags_then_end_tags": "<br>" * 9_999 + "</p>" * 9_999,
}


@pytest.mark.parametrize("name", sorted(HOSTILE_PAGES))
def test_hostile_pages_are_cheap_to_extract(name):
    """Measured in a fresh process per case these stay under ~0.4 s and ~35 MB of RSS; the
    bounds here are loose enough not to flake on a slow machine, tight enough to catch the
    old behaviour (seconds of CPU, 80-150 MB per hostile tag)."""
    markup = HOSTILE_PAGES[name]
    content = markup.encode("utf-8")[:MAX_BODY_BYTES]

    started = time.perf_counter()
    extract_from_html(markup)
    extractor._about_context_from_bytes(content)
    assert time.perf_counter() - started < 2.0

    tracemalloc.start()
    try:
        extract_from_html(markup)
        extractor._about_context_from_bytes(content)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 64 * 1024 * 1024, f"{name}: {peak / 2**20:.0f} MB"


def test_tree_builder_handles_end_tags_in_linear_time():
    # Past the tag budget on purpose, so the builder itself is measured: bs4's own list of
    # closed void elements makes this quadratic (about 5 s); the tally makes it linear.
    markup = "<br>" * 30_000 + "</p>" * 30_000
    started = time.perf_counter()
    BeautifulSoup(markup, builder=extractor._TreeBuilder)
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    "markup",
    [
        "<p>a<br>b</br>c</p>",
        "<br></br></br><img></img><p>x</p></p>",
        "<div><br><br><hr></br></hr></br></br></div>",
        "<p><input></input><input></p></input>tail",
        '<meta charset="latin-1"><meta http-equiv="Content-Type" content="text/html; charset=x">',
    ],
)
def test_tree_builder_builds_the_same_tree_as_beautifulsoup(markup):
    def shape(soup):
        return [
            (tag.name, dict(tag.attrs), [str(s) for s in tag.find_all(string=True, recursive=False)])
            for tag in soup.find_all(True)
        ]

    ours = BeautifulSoup(markup, builder=extractor._TreeBuilder)
    theirs = BeautifulSoup(markup, "html.parser")
    assert shape(ours) == shape(theirs)
    assert ours.get_text("|") == theirs.get_text("|")


def test_a_tag_over_the_attribute_bound_is_read_as_text():
    markup = "<p>before</p><a" + " x" * 500 + "><p>after</p>"
    bounded = extractor._bounded_markup(markup)
    assert bounded.startswith("<p>before</p>&lt;a x x")
    assert bounded.endswith("<p>after</p>")
    ok = "<a" + " x" * extractor.MAX_TAG_ATTRIBUTES + ">"
    assert extractor._bounded_markup(ok) == ok


def test_long_separator_runs_are_shortened_keeping_a_line_break():
    markup = "<p>one" + " " * 5000 + "\n" + " " * 10 + "two</p>"
    bounded = extractor._bounded_markup(markup)
    assert "\n" in bounded and len(bounded) < len(markup)
    data = extract_from_html(markup)
    assert data.raw_text == "one two"


def test_markup_is_cut_at_the_tag_budget():
    markup = "<i>" * (extractor.MAX_TAGS + 50)
    assert extractor._bounded_markup(markup) == "<i>" * (extractor.MAX_TAGS - 1)
