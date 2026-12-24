"""Every panel heading opens an explainer popover with exactly 3 links, the first to Wikipedia.

Parses dashboard/index.html only; links are not fetched (tests never hit the network).
"""

from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

PAGE = Path(__file__).resolve().parent.parent / "dashboard" / "index.html"
PANELS = {"p-price", "p-curve", "p-inv", "p-sup", "p-pos"}


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []  # (tag, attrs) of open elements
        self.cards = {}  # popover id -> list of link attrs
        self.openers = {}  # popover id -> id of the enclosing heading, or None
        self.card = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "popover" in a:
            self.card = a["id"]
            self.cards[self.card] = []
        if tag == "a" and self.card:
            self.cards[self.card].append(a)
        target = a.get("popovertarget")
        if tag == "button" and target and a.get("popovertargetaction") != "hide":
            headings = [x.get("id") for t, x in self.stack if t in ("h2", "h3")]
            self.openers[target] = headings[-1] if headings else None
        if tag not in ("br", "img", "input", "meta", "link"):
            self.stack.append((tag, a))

    def handle_endtag(self, tag):
        while self.stack:
            t, a = self.stack.pop()
            if "popover" in a:
                self.card = None
            if t == tag:
                break


def parse():
    p = Page()
    p.feed(PAGE.read_text(encoding="utf-8"))
    return p


def test_every_panel_heading_opens_an_explainer():
    p = parse()
    headed = {h for h in p.openers.values() if h}
    assert PANELS <= headed
    # the signal strip's heading is filled in by script, so its button sits beside it
    assert "x-signals" in p.openers
    for target in p.openers:
        assert target in p.cards, f"{target} has no popover"


def test_explainers_have_wikipedia_and_two_other_links():
    p = parse()
    assert len(p.cards) == 6
    for card, links in p.cards.items():
        hosts = [urlparse(a["href"]).hostname for a in links]
        assert len(links) == 3, card
        assert hosts[0] == "en.wikipedia.org", card
        assert "en.wikipedia.org" not in hosts[1:], card
        for a in links:
            assert a["href"].startswith("https://"), a["href"]
            assert a.get("target") == "_blank" and a.get("rel") == "noopener", a["href"]
