"""Index the cards in saved HTML so the app can read them a page at a time."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
import re

PAGE_SIZE = 16
SECTIONS = frozenset({"papers", "industry", "trials", "conferences", "policy"})
_RECORD = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Card:
    start: int
    end: int
    key: str


class _CardIndex(HTMLParser):
    def __init__(self, html: str):
        super().__init__(convert_charrefs=False)
        self.html = html
        self.lines = [0, *(match.end() for match in re.finditer("\n", html))]
        self.sections: list[str] = []
        self.cards: dict[str, list[Card]] = {}
        self.depth = 0
        self.start = 0
        self.key = ""

    def position(self):
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag == "section":
            self.sections.append(dict(attrs).get("id") or "")
        elif tag == "details":
            if self.depth:
                self.depth += 1
            elif self.sections and self.sections[-1] in SECTIONS and "card" in (dict(attrs).get("class") or "").split():
                self.depth, self.start, self.key = 1, self.position(), ""
        elif self.depth and tag == "span":
            key = dict(attrs).get("data-report-record") or ""
            if _RECORD.fullmatch(key):
                self.key = key

    def handle_endtag(self, tag):
        if tag == "details" and self.depth:
            self.depth -= 1
            if not self.depth and self.sections and self.sections[-1] in SECTIONS:
                end = self.html.find(">", self.position()) + 1
                self.cards.setdefault(self.sections[-1], []).append(Card(self.start, end, self.key))
        elif tag == "section" and self.sections:
            self.sections.pop()


@dataclass(frozen=True)
class SavedReport:
    html: str
    sections: dict[str, list[Card]]
    records: dict[str, Card]

    def render_cards(self, cards):
        return "\n".join(self.html[card.start:card.end] for card in cards)

    def initial(self, run_id: int, language: str) -> str:
        labels = {"zh": ("加载更多", "完整日报"), "en": ("Load more", "Full report"),
                  "ru": ("Показать ещё", "Полный отчёт")}
        more, full = labels.get(language, labels["zh"])
        cuts = []
        for section, cards in self.sections.items():
            if len(cards) <= PAGE_SIZE:
                continue
            link = (f'<p class="report-pager"><a class="minibtn" href="/history/{run_id}/report?full=1#{section}" '
                    f'data-report-page="{section}" data-offset="{PAGE_SIZE}" data-total="{len(cards)}">{more}</a> '
                    f'<span role="status">{PAGE_SIZE} / {len(cards)}</span> · '
                    f'<a class="ext" href="/history/{run_id}/report?full=1#{section}">{full}</a></p>')
            cuts.append((cards[PAGE_SIZE].start, cards[-1].end, link))
        if not cuts:
            return self.html
        chunks = []
        cursor = 0
        for start, end, replacement in sorted(cuts):
            chunks.extend((self.html[cursor:start], replacement))
            cursor = end
        chunks.append(self.html[cursor:])
        return "".join(chunks)


@lru_cache(maxsize=4)
def _read(path: Path, revision: tuple[int, int, int]) -> SavedReport:
    html = path.read_text(encoding="utf-8", errors="replace")
    parser = _CardIndex(html)
    parser.feed(html)
    parser.close()
    records = {card.key: card for cards in parser.cards.values() for card in cards if card.key}
    return SavedReport(html, parser.cards, records)


def read_report(path: Path) -> SavedReport:
    info = path.stat()
    return _read(path.resolve(), (info.st_ino, info.st_mtime_ns, info.st_size))
