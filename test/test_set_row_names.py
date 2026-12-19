#!/usr/bin/env python3
"""Test that set list and gallery rows find cards whose name has special characters.

The wiki writes "Sky Striker Ace = Zero" as "Sky Striker Ace {{=}} Zero" in a row, and
"Jinzo 7" as "Jinzo #7". Both lost their printings or images without a word.

Run with `PYTHONPATH=src python test/test_set_row_names.py` (or with pytest).
"""
import logging
import uuid

import wikitextparser

from ygojson.database import *
from ygojson.importers import yugipedia

SET_PAGE = """{{Infobox set
| en_name         = Duelist's Advance
| na_release_date = July 3, 2025
}}

== Lists ==
{{Set navigation
| lists        = EN
| 1e_galleries = EN
}}
"""

PAGES = {
    "Set Card Lists:Duelist's Advance (TCG-EN)": """{{Set list|region=EN|rarities=Common|
DUAD-EN049; Sky Striker Ace {{=}} Zero; Secret Rare
DUAD-EN050; Jinzo #7
DUAD-EN051; Not a Page
}}""",
    "Set Card Galleries:Duelist's Advance (TCG-EN-1E)": """{{Set gallery|rarity=Common|
DUAD-EN049; \u200eSky Striker Ace {{=}} Zero; Secret Rare
DUAD-EN050; Jinzo #7
DUAD-EN052; Not a Page Either
}}""",
}

CARDS = {"Sky Striker Ace = Zero": 1, "Jinzo 7": 2}


class FakeBatcher:
    """Answers the importer's requests right away. Like the real one, it doesn't answer
    for a page that doesn't exist."""

    idsToNames = {0: "Duelist's Advance"}
    namesToIDs = CARDS

    def getPageID(self, page):
        def decorator(callback):
            if page in CARDS:
                callback(CARDS[page], page)

        return decorator

    def getPageContents(self, page):
        def decorator(callback):
            if page in PAGES:
                callback(PAGES[page])

        return decorator

    def getImageURL(self, page):
        return lambda callback: callback(page[len("File:") :])

    def flushPendingOperations(self):
        pass


def import_set() -> Set:
    yugipedia.UNRESOLVED_SET_LIST_ROWS.clear()
    yugipedia.SKIPPED_SET_LIST_ROWS.clear()
    db = Database()
    for name, page_id in CARDS.items():
        db.add_card(
            Card(
                id=uuid.uuid4(),
                text={Language.ENGLISH: CardText(name=name)},
                card_type=CardType.MONSTER,
                yugipedia_pages=[ExternalIdPair(name, page_id)],
            )
        )
    data = wikitextparser.parse(SET_PAGE)
    set_ = Set(id=uuid.uuid4())
    assert yugipedia.parse_tcg_ocg_set(
        db, FakeBatcher(), 0, set_, data, SET_PAGE, data.templates[0]
    )
    return set_


def test_rows_give_printings_and_images():
    set_ = import_set()
    names = {x.card.text[Language.ENGLISH].name for c in set_.contents for x in c.cards}
    assert names == set(CARDS)
    images = set_.locales[Locale.ENGLISH].card_images[SetEdition.FIRST]
    assert {x.card.text[Language.ENGLISH].name: url for x, url in images.items()} == {
        "Sky Striker Ace = Zero": "SkyStrikerAceZero-DUAD-EN-ScR-1E.png",
        "Jinzo 7": "Jinzo7-DUAD-EN-C-1E.png",
    }


def test_rows_without_a_page_are_reported():
    import_set()
    messages = []
    handler = logging.Handler()
    handler.emit = lambda record: messages.append(record.getMessage())
    logging.getLogger().addHandler(handler)
    try:
        yugipedia.report_skipped_set_list_rows()
    finally:
        logging.getLogger().removeHandler(handler)
    assert len([x for x in messages if "(page not found)" in x]) == 2
    assert any("DUAD-EN051" in x for x in messages)
    assert any("DUAD-EN052" in x for x in messages)
    assert messages[-1].endswith("2 page not found")


if __name__ == "__main__":
    for name, test in [*globals().items()]:
        if name.startswith("test_"):
            test()
            print(f"[OK] {name}")
