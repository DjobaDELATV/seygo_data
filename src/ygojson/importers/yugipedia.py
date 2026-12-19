# Import data from Yugipedia (https://yugipedia.com).
import atexit
import datetime
import itertools
import json
import logging
import math
import os.path
import random
import re
import time
import typing
import urllib.parse
import uuid
import xml.etree.ElementTree

import requests
import tqdm
import wikitextparser

from ..database import *
from ..series_aliases import BAD_TO_GOOD_SERIES_UUIDS

API_URL = "https://yugipedia.com/api.php"
RATE_LIMIT = 1.1
TIME_TO_JUST_REDOWNLOAD_ALL_PAGES = 30 * 24 * 60 * 60  # 1 month-ish

_last_access = time.time()


MAX_RETRIES = 10
MAX_QUERY_ERROR_RETRIES = 15  # transient errors (e.g. DBConnectionError) can outlast MAX_RETRIES's flat wait, so give them more attempts with backoff


def make_request(rawparams: typing.Dict[str, str], n_tries=0) -> requests.Response:
    global _last_access

    now = time.time()
    elapsed = now - _last_access
    if elapsed < RATE_LIMIT:
        time.sleep(RATE_LIMIT - elapsed)
    _last_access = time.time()

    params = {
        "format": "json",
        "utf8": "1",
        "formatversion": "2",
        "redirects": "1",
    }
    params.update(rawparams)

    if logging.getLogger().getEffectiveLevel() <= logging.DEBUG:
        logging.debug(f"Making request: {json.dumps(params)}")

    if n_tries >= MAX_RETRIES:
        raise RuntimeError(
            f"Yugipedia API failed after {MAX_RETRIES} retries for params: {json.dumps(rawparams)}"
        )

    wait = min(
        RATE_LIMIT * 5 * (2**n_tries), 3600
    )  # exponential backoff: ~5s, 11s, 22s, 44s...
    try:
        response = requests.get(
            API_URL,
            params=params,
            headers={
                "User-Agent": USER_AGENT,
            },
            timeout=30,
        )
        if logging.getLogger().getEffectiveLevel() <= logging.DEBUG:
            logging.debug(
                f"Got response: {response.status_code} {response.reason} {response.text}"
            )
        if not response.ok:
            logging.error(
                f"Yugipedia server returned {response.status_code}: {response.reason}; waiting {wait:.0f}s and retrying (attempt {n_tries + 1}/{MAX_RETRIES})..."
            )
            time.sleep(wait)
            return make_request(rawparams, n_tries + 1)
        return response
    except (
        requests.exceptions.Timeout,
        requests.exceptions.ConnectionError,
        requests.exceptions.ChunkedEncodingError,  # body cut off mid-transfer
    ):
        logging.error(
            f"connection error or timeout; waiting {wait:.0f}s and retrying (attempt {n_tries + 1}/{MAX_RETRIES})..."
        )
        time.sleep(wait)
        return make_request(rawparams, n_tries + 1)


class WikiPage:
    id: int
    name: str

    def __init__(self, id: int, name: str) -> None:
        self.id = id
        self.name = name


class ChangeType(enum.Enum):
    CATEGORIZE = "categorize"
    EDIT = "edit"
    EXTERNAL = "external"
    LOG = "log"
    NEW = "new"


class ChangelogEntry(WikiPage):
    type: ChangeType

    def __init__(self, id: int, name: str, type: ChangeType) -> None:
        super().__init__(id, name)
        self.type = type


def paginate_query(query) -> typing.Iterable:
    # The API refuses more than BATCH_MAX values, and a "|" in a title splits it in many
    for param in ("titles", "pageids"):
        values = str(query.get(param, "")).split("|")
        if len(values) > BATCH_MAX:
            logging.warning(
                f"Splitting a query with {len(values)} {param} into batches of {BATCH_MAX}: {query[param][:500]}"
            )
            for i in range(0, len(values), BATCH_MAX):
                yield from paginate_query(
                    {**query, param: "|".join(values[i : i + BATCH_MAX])}
                )
            return

    query = query.copy()
    n_tries = 0
    while True:
        response = make_request(query)
        try:
            in_json = response.json()
        except requests.exceptions.JSONDecodeError:
            raise RuntimeError(
                f"Yugipedia API returned an empty response after {n_tries} retries"
            )
        if "error" in in_json:
            n_tries += 1
            if n_tries >= MAX_QUERY_ERROR_RETRIES:
                raise RuntimeError(
                    f"Yugipedia API kept returning errors after {MAX_QUERY_ERROR_RETRIES} retries: {json.dumps(in_json['error'])}"
                )
            wait = min(RATE_LIMIT * 30 * (2 ** (n_tries - 1)), 600)
            logging.error(
                f"Yugipedia API returned error: {json.dumps(in_json['error'])}; waiting {wait:.0f}s and retrying (attempt {n_tries}/{MAX_QUERY_ERROR_RETRIES})..."
            )
            time.sleep(wait)
            continue

        if "query" not in in_json:
            raise ValueError(
                f"Got bad JSON: {json.dumps(in_json)} from query: {json.dumps(query)}"
            )
        yield in_json["query"]
        if "continue" in in_json:
            query.update(in_json["continue"])
        else:
            break


CAT_TCG_CARDS = "Category:TCG cards"
CAT_OCG_CARDS = "Category:OCG cards"
CAT_TOKENS = "Category:Monster Tokens"
CAT_SKILLS = "Category:Skill Cards"
CAT_DL_SKILLS = "Category:Yu-Gi-Oh! Duel Links Skills"
CAT_UNUSABLE = "Category:Unusable cards"
CAT_MD_UNCRAFTABLE = "Category:Yu-Gi-Oh! Master Duel cards that cannot be crafted"
CAT_MD_CARDS = "Category:Yu-Gi-Oh! Master Duel cards"
CAT_DL_CARDS = "Category:Yu-Gi-Oh! Duel Links cards"
CAT_ARCHETYPES = "Category:Archetypes"
CAT_SERIES = "Category:Series"
CAT_RUSH_DUEL_SERIES = "Category:Rush Duel series"

SET_CATS = [
    "Category:TCG sets",
    "Category:OCG sets",
    "Category:Yu-Gi-Oh! Master Duel sets",
    "Category:Yu-Gi-Oh! Duel Links sets",
    "Category:Preconstructed Decks",  # for specifically the Speed Duel box decks, because for some reason they have no format category in Yugipedia
    "Category:+1 Expansion Packs",  # category page missing on Yugipedia, not reachable via OCG sets hierarchy
    "Category:+1 Assist Packs",  # category page missing on Yugipedia, not reachable via OCG sets hierarchy
    # category pages below are missing on Yugipedia, so they're not reachable via the TCG/OCG sets hierarchy
    "Category:Ultimate Tournament Packs",
    "Category:Winner's Packs",
    "Category:Genesys Packs",
    "Category:Hidden Chapter Packs",
    "Category:Event Packs",
    "Category:Boss Duel Decks",
    "Category:Asian-English Tournament Packs",
    "Category:Simplified Chinese Tournament Packs",
    "Category:Perfect Rulebook promotional cards",
    "Category:OCG book promotional cards",
    "Category:Weekly Shonen Jump Jump Pack promotional cards",
    "Category:Korean National Championship promotional cards",
    "Category:Master Guide promotional cards",
    "Category:Premiere! promotional cards",
    "Category:TCG bundles",
    "Category:Complement Packs",
    "Category:Duelist Sets",
    "Category:OCG Special Edition Sets",
]

SET_PAGES = [
    '"Dark Magician" Giveaway for 1000 People!',
    "20th Anniversary Set",
    "Boss Duel",
    "Classic Times Event Special Pack Vol.1",
    "Classic Times Event Special Pack Vol.2",
    "Classic Times Event Ultimate Pack Vol.1",
    "Concept Duel 1",
    "Concept Duel 2",
    "Concept Duel 3",
    "Demo Speed Dueling kit",
    "Duel Disk - Yusei Version",
    "Duel Disk - Yusei Version DX",
    "Duel Disk - Yusei Version DX - Limited Edition",
    "Duel Field EX Epic of Noble Knights: Holy Sword of Guidance",
    "Duelist Box",
    "Duelist Pack Collection",
    "Duelist Set DX: Double Union",
    "E Jump lottery prize card",
    "Jump Pack 2014 Issue 1 promotional card",
    "Jump Pack 2014 Issue 2 promotional card",
    "Jump Pack 2014 Issue 3 promotional card",
    "National Championship 2010 TOP 8",
    "National Championship 2011 (Korean)",
    "National Championship 2013 (Korean)",
    "SJ Jump Pack Fall 2019 promotional card",
    "SJ Jump Pack Spring 2020 promotional card",
    "Selection BOX Mini Vol.04",
    "Selection BOX Mini Vol.05",
    "Selection BOX Mini Vol.06",
    "Selection BOX Mini Vol.07",
    "Selection BOX Mini Vol.08",
    "Shonen Jump Scholastic Edition Vol. 9, Issue 1 promotional card",
    "Structure Deck EX: Masters of Chaos",
    "Structure Deck: HERO Rising",
    "Structure Deck: Legendary Warriors",
    "Structure Deck: Return of the Red-Eyes",
    "WSJ Jump Pack Fall 2017 promotional card",
    "WSJ Jump Pack Fall 2018 promotional card",
    "WSJ Jump Pack Spring 2018 promotional card",
    "WSJ Jump Pack Spring 2019 promotional card",
    "Warriors Unite",
]
"""Sets we want that are in no useful category."""

MD_SETS_WITH_UPDATE_LOG = {"Legacy Pack"}
"""Master Duel sets whose "Set Card Lists:" table is no longer maintained, but whose page logs the cards added and removed since release."""

CAT_ALL_SETS = "Category:All sets"

IGNORED_SET_CATS = [
    # out of scope
    "Category:Video game sets",
    "Category:Video game promotional cards",
    "Category:Yu-Gi-Oh! Rush Duel sets",
    "Category:Yu-Gi-Oh! Rush Duel Half Decks",
    "Category:Rush Duel Booster Packs",
    "Category:Yu-Gi-Oh! Duel Links Super Mini BOXes",
    "Category:Merchandise",
    "Category:DDM Sets",
    "Category:Bandai OCG sets",
    "Category:Collector's cards sets",
    "Category:Collectible card series",
    "Category:Deformed Ball Chain",
    "Category:Unreleased material",
    "Category:Yu-Gi-Oh! GX Duel Academy",
    "Category:Yu-Gi-Oh! Monster Capsule: Breed and Battle",
    # real products we don't import for now
    "Category:Book promotional cards",
    "Category:Battle Kits",
]
"""Categories (searched recursively) of sets we knowingly don't import. Anything in CAT_ALL_SETS that's neither here nor in SET_CATS gets reported."""

IGNORED_SET_PAGES = {
    "BAM Legend All-Stars",
    "Classic Times Event Entry Pack Vol.1",
    "Classic Times Event Entry Pack Vol.2",
    "Obscure Devastation",
    "Series 1 (BAM)",
    "Series 2 (BAM)",
    "Side Series (BAM)",
    "Star Pack 2014 Beginner's Kit",
    "Star Pack ARC-V Beginner's Kit",
    "Summer Festival 2013",
    "Winter Festival 2013",
    "Yu-Gi-Oh! the Movie VHS and DVD promotional cards",
}
"""Same as IGNORED_SET_CATS, for sets in no useful category."""

UNCOVERED_SETS_FILENAME = "uncovered_sets.md"
DELETED_PAGES_FILENAME = "deleted_pages.md"
MAX_DELETED_PAGE_REMOVALS = 20
"""Above this many removals in one run, assume Yugipedia answered wrong and remove nothing."""

BANLIST_CATS = {
    "tcg": "Category:TCG Advanced Format Forbidden & Limited Lists",
    "ocg": "Category:OCG Forbidden & Limited Lists",
    "ocg-kr": "Category:Korean OCG Forbidden & Limited Lists",
    # "ocg-ae": "Category:Asian-English OCG Forbidden & Limited Lists",
    # "ocg-tc": "Category:Traditional Chinese OCG Forbidden & Limited Lists",
    "ocg-sc": "Category:Simplified Chinese OCG Forbidden & Limited Lists",
    "speed": "Category:TCG Speed Duel Forbidden & Limited Lists",
    "masterduel": "Category:Yu-Gi-Oh! Master Duel Forbidden & Limited Lists",
    "duellinks": "Category:Yu-Gi-Oh! Duel Links Forbidden & Limited Lists",
}
CAT_BANLIST_GENESYS = "Category:Genesys Point Lists"

# Current TCG/OCG statuses, as computed by Yugipedia's card template and stored in Semantic MediaWiki.
# Banlists only mention cards that are (or were) restricted, so this is the only Yugipedia source
# telling us an unrestricted card is Unlimited (previously, only Yaml Yugi provided that).
CARD_STATUS_PROPERTIES = {
    Format.TCG: "TCG status",
    Format.OCG: "OCG status",
}
CARD_STATUS_TO_LEGALITY = {
    "unlimited": Legality.UNLIMITED,
    "semi-limited": Legality.SEMILIMITED,
    "limited": Legality.LIMITED,
    "forbidden": Legality.FORBIDDEN,
    "not yet released": Legality.UNRELEASED,
}
CARD_STATUSES_IGNORED = {"illegal", "legal"}  # non-playable cards and tokens
SMW_ASK_LIMIT = 5000  # Yugipedia silently resets offsets above this, so we paginate by modification date
SMW_ASK_PAGE = 500  # asking for SMW_ASK_LIMIT results at once can take longer than the request timeout

DBID_SUFFIX = "_database_id"
DBNAME_SUFFIX = "_name"
RELDATE_SUFFIX = "_release_date"

EXT_PREFIX = "extension::"
FILE_PREFIX = "file::"


def get_card_pages(batcher: "YugipediaBatcher") -> typing.Iterable[int]:
    with tqdm.tqdm(total=3, desc="Fetching Yugipedia card list") as progress_bar:
        result = []
        seen = set()

        @batcher.getCategoryMembers(CAT_TCG_CARDS)
        def catMem1(members: typing.List[int]):
            result.extend(x for x in members if x not in seen)
            seen.update(members)
            progress_bar.update(1)

        @batcher.getCategoryMembers(CAT_OCG_CARDS)
        def catMem2(members: typing.List[int]):
            result.extend(x for x in members if x not in seen)
            seen.update(members)
            progress_bar.update(1)

        # Tokens that were never printed are in neither of the above
        @batcher.getCategoryMembers(CAT_TOKENS)
        def catMem3(members: typing.List[int]):
            result.extend(x for x in members if x not in seen)
            seen.update(members)
            progress_bar.update(1)

        return result


def get_set_pages(batcher: "YugipediaBatcher") -> typing.Iterable[int]:
    with tqdm.tqdm(
        total=len(SET_CATS), desc="Fetching Yugipedia set list"
    ) as progress_bar:
        result = []
        seen = set()

        for cat in SET_CATS:

            @batcher.getCategoryMembersRecursive(cat)
            def catMem(members: typing.List[int]):
                result.extend(x for x in members if x not in seen)
                seen.update(members)
                progress_bar.update(1)

        for page in SET_PAGES:

            @batcher.getPageID(page)
            def onGetID(pageid: int, _: str):
                if pageid not in seen:
                    result.append(pageid)
                    seen.add(pageid)

        batcher._executeGetPageIDBatch()

        return result


def get_uncovered_set_pages(
    batcher: "YugipediaBatcher", known_sets: typing.Iterable[int]
) -> typing.List[str]:
    """Titles of the sets on Yugipedia that SET_CATS doesn't reach and that we don't knowingly ignore."""
    known = set(known_sets)
    seen_cats: typing.Set[typing.Union[int, str]] = set()

    def add_category(cat: typing.Union[int, str]):
        # subcategories can loop, unlike what getCategoryMembersRecursive expects
        if cat in seen_cats:
            return
        seen_cats.add(cat)

        @batcher.getCategoryMembers(cat)
        def onGetMembers(members: typing.List[int]):
            known.update(members)

        @batcher.getSubcategories(cat)
        def onGetSubcats(subcats: typing.List[int]):
            for subcat in subcats:
                add_category(subcat)

    for cat in IGNORED_SET_CATS:
        add_category(cat)

    @batcher.getCategoryMembers(CAT_ALL_SETS)
    def onGetAllSets(members: typing.List[int]):
        pass  # only used to fill categoryMembersCache, which also knows member titles

    return sorted(
        x.name
        for x in batcher.categoryMembersCache.get(
            batcher.namesToIDs.get(CAT_ALL_SETS, CAT_ALL_SETS), []
        )
        if x.type == CategoryMemberType.PAGE
        and x.id not in known
        and x.name not in IGNORED_SET_PAGES
    )


def report_uncovered_sets(
    batcher: "YugipediaBatcher", known_sets: typing.Iterable[int]
):
    """Warns of sets we may be missing, and leaves a report in TEMP_DIR for the nightly to publish."""
    path = os.path.join(TEMP_DIR, UNCOVERED_SETS_FILENAME)
    if os.path.exists(path):
        os.remove(path)

    uncovered = get_uncovered_set_pages(batcher, known_sets)
    if not uncovered:
        return

    logging.warning(f"Found {len(uncovered)} sets not covered by SET_CATS: {uncovered}")
    os.makedirs(TEMP_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        file.write(
            "Ces sets sont sur Yugipedia mais ni importés ni ignorés. Pour chacun : "
            "ajouter sa catégorie à `SET_CATS`, ou à `IGNORED_SET_CATS` / `IGNORED_SET_PAGES`.\n\n"
        )
        for title in uncovered:
            url = "https://yugipedia.com/wiki/" + title.replace(" ", "_")
            file.write(f"- [{title}]({url})\n")


def _get_gone_page_ids(
    page_ids: typing.Collection[int],
) -> typing.Optional[typing.Dict[int, str]]:
    """Asks Yugipedia which of these pages were deleted or turned into redirects.
    Returns None if Yugipedia didn't give a clear answer, so nothing gets removed on a bad response.
    """
    result: typing.Dict[int, str] = {}
    ids = sorted(page_ids)
    for i in tqdm.tqdm(
        range(0, len(ids), 50), desc="Checking for deleted Yugipedia pages"
    ):
        batch = ids[i : i + 50]
        try:
            response = make_request(
                {"action": "query", "pageids": "|".join(str(x) for x in batch)}
            ).json()
        except (RuntimeError, ValueError) as e:
            logging.warning(f"Could not check for deleted Yugipedia pages: {e}")
            return None
        if "error" in response or "query" not in response:
            logging.warning(
                f"Could not check for deleted Yugipedia pages: {response.get('error')}"
            )
            return None
        pages = response["query"].get("pages", [])
        if any(page.get("invalid") for page in pages):
            logging.warning(
                "Yugipedia found some page IDs invalid; not removing anything"
            )
            return None
        present = {page["pageid"] for page in pages if not page.get("missing")}
        for page in pages:
            if page.get("missing"):
                result[page["pageid"]] = "supprimée"
        for pageid in batch:
            # make_request follows redirects, so a page that is now a redirect comes back as its target
            if pageid not in present and pageid not in result:
                result[pageid] = "redirection"
    return result


def remove_deleted_pages(
    db: Database,
    known_pages: typing.Iterable[int],
    *,
    check_cards: bool,
    check_sets: bool,
):
    """Removes cards and sets whose Yugipedia pages were all deleted (a vandal's fake card, or a page
    recreated under another title, which would otherwise leave a duplicate behind),
    and leaves a report in TEMP_DIR for the nightly to publish."""
    path = os.path.join(TEMP_DIR, DELETED_PAGES_FILENAME)
    if os.path.exists(path):
        os.remove(path)

    known = set(known_pages)
    cards = (
        list({card.id: card for card in [*db.cards, *db.skills]}.values())
        if check_cards
        else []
    )
    candidate_cards = [
        card
        for card in cards
        if card.yugipedia_pages
        and not any(page.id in known for page in card.yugipedia_pages)
    ]
    candidate_sets = [
        set_
        for set_ in (db.sets if check_sets else [])
        if set_.yugipedia and set_.yugipedia.id not in known
    ]
    if not candidate_cards and not candidate_sets:
        return

    gone = _get_gone_page_ids(
        {page.id for card in candidate_cards for page in card.yugipedia_pages}
        | {set_.yugipedia.id for set_ in candidate_sets}
    )
    if gone is None:
        return

    gone_sets = [set_ for set_ in candidate_sets if set_.yugipedia.id in gone]
    gone_cards = [
        card
        for card in candidate_cards
        if all(page.id in gone for page in card.yugipedia_pages)
    ]
    if not gone_sets and not gone_cards:
        return

    # (object, reason it was kept or None if it can be removed)
    set_results: typing.List[typing.Tuple[Set, typing.Optional[str]]] = []
    for set_ in gone_sets:
        printings = {
            id(printing)
            for content in set_.contents
            for printing in [*content.cards, *content.removed_cards]
        }
        users = [
            f"produit {product.name.get(Language.ENGLISH, product.id)}"
            for product in db.products
            if any(
                pack.set is set_
                for contents in product.contents
                for pack in contents.packs
            )
        ] + [
            f"distribution {distro.name or distro.id}"
            for distro in db.distros
            if any(
                getattr(slot, "set", None) is set_
                or any(id(x) in printings for x in getattr(slot, "cards", []))
                for slot in distro.slots
            )
        ]
        if any(content.ygoprodeck for content in set_.contents):
            set_results.append((set_, "aussi connu de YGOPRODeck"))
        elif users:
            set_results.append((set_, "encore utilisé par : " + ", ".join(users)))
        else:
            set_results.append((set_, None))

    # sets removed now no longer count as using a card
    remaining_sets = {set_.id for set_ in db.sets} - {
        set_.id for set_, reason in set_results if reason is None
    }
    card_results: typing.List[typing.Tuple[Card, typing.Optional[str]]] = []
    for card in gone_cards:
        users = (
            [
                f"set {set_.name.get(Language.ENGLISH, set_.id)}"
                for set_ in db.sets
                if set_.id in remaining_sets
                and any(
                    printing.card is card
                    for content in set_.contents
                    for printing in [*content.cards, *content.removed_cards]
                )
            ]
            + [
                f"série {series.name.get(Language.ENGLISH, series.id)}"
                for series in db.series
                if card in series.members
            ]
            + [
                f"produit {product.name.get(Language.ENGLISH, product.id)}"
                for product in db.products
                if any(
                    pack.card is card
                    for contents in product.contents
                    for pack in contents.packs
                )
            ]
            + [
                f"distribution {distro.name or distro.id}"
                for distro in db.distros
                if any(
                    printing.card is card
                    for slot in distro.slots
                    for printing in getattr(slot, "cards", [])
                )
            ]
        )
        if card.ygoprodeck or card.yamlyugi_id:
            card_results.append((card, "aussi connue de YGOPRODeck / Yaml Yugi"))
        elif users:
            card_results.append((card, "encore utilisée par : " + ", ".join(users)))
        else:
            card_results.append((card, None))

    n_removable = sum(1 for _, reason in [*set_results, *card_results] if not reason)
    too_many = n_removable > MAX_DELETED_PAGE_REMOVALS
    if too_many:
        logging.warning(
            f"{n_removable} cards/sets have deleted Yugipedia pages, more than {MAX_DELETED_PAGE_REMOVALS}; removing none of them"
        )
    else:
        for set_, reason in set_results:
            if not reason:
                logging.info(
                    f"Removing set with deleted Yugipedia page: {set_.yugipedia.name}"
                )
                db._remove_set(set_)
        for card, reason in card_results:
            if not reason:
                logging.info(
                    f"Removing card with deleted Yugipedia page: {card.yugipedia_pages[0].name}"
                )
                db._remove_card(card)

    def line(name: str, pages: typing.List[ExternalIdPair], id: uuid.UUID) -> str:
        links = ", ".join(
            f"[{page.name}](https://yugipedia.com/wiki/{page.name.replace(' ', '_')}) ({gone[page.id]})"
            for page in pages
        )
        return f"- **{name}** — {links} — `{id}`"

    os.makedirs(TEMP_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        file.write(
            f"Run du {datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M')} UTC : "
            "pages Yugipedia supprimées ou devenues des redirections.\n\n"
        )
        if too_many:
            file.write(
                f"⚠️ **Rien n'a été retiré** : {n_removable} retraits dépassent la limite de "
                f"{MAX_DELETED_PAGE_REMOVALS} (`MAX_DELETED_PAGE_REMOVALS`). Vérifier que Yugipedia "
                "répond correctement avant de retirer ces entrées.\n\n"
            )
        for (removed_title, kept_title), results, name_of, pages_of in (
            (
                ("Sets retirés", "Sets gardés, à vérifier"),
                set_results,
                lambda x: x.name.get(Language.ENGLISH, x.yugipedia.name),
                lambda x: [x.yugipedia],
            ),
            (
                ("Cartes retirées", "Cartes gardées, à vérifier"),
                card_results,
                lambda x: x.text[Language.ENGLISH].name
                if Language.ENGLISH in x.text
                else x.yugipedia_pages[0].name,
                lambda x: x.yugipedia_pages,
            ),
        ):
            removed = [x for x, reason in results if not reason and not too_many]
            kept = [(x, reason) for x, reason in results if reason or too_many]
            if removed:
                file.write(f"### {removed_title}\n\n")
                for x in removed:
                    file.write(line(name_of(x), pages_of(x), x.id) + "\n")
                file.write("\n")
            if kept:
                file.write(f"### {kept_title}\n\n")
                for x, reason in kept:
                    file.write(
                        line(name_of(x), pages_of(x), x.id)
                        + (f" — {reason}" if reason else "")
                        + "\n"
                    )
                file.write("\n")


def get_series_pages(batcher: "YugipediaBatcher") -> typing.Iterable[int]:
    with tqdm.tqdm(total=2, desc="Fetching Yugipedia series list") as progress_bar:
        result = []
        seen = set()

        @batcher.getCategoryMembers(CAT_ARCHETYPES)
        def catMem1(members: typing.List[int]):
            result.extend(x for x in members if x not in seen)
            seen.update(members)
            progress_bar.update(1)

        @batcher.getCategoryMembers(CAT_SERIES)
        def catMem2(members: typing.List[int]):
            result.extend(x for x in members if x not in seen)
            seen.update(members)
            progress_bar.update(1)

        return result


def get_skill_pages(batcher: "YugipediaBatcher") -> typing.Iterable[int]:
    with tqdm.tqdm(total=1, desc="Fetching Yugipedia skill list") as progress_bar:
        result = []
        seen = set()

        @batcher.getCategoryMembersRecursive(CAT_DL_SKILLS)
        def catMem(members: typing.List[int]):
            result.extend(x for x in members if x not in seen)
            seen.update(members)
            progress_bar.update(1)

        return result


class SkillReleaseDates(typing.NamedTuple):
    """Dates the Duel Links Skill release table template looks up when not given explicitly."""

    event_starts: typing.Dict[str, typing.List[typing.Optional[datetime.date]]]
    event_ends: typing.Dict[str, typing.List[typing.Optional[datetime.date]]]
    character_releases: typing.Dict[str, datetime.date]


def _smw_raw_to_date(raw: str) -> typing.Optional[datetime.date]:
    # SMW raw dates look like "1/2024/12/24"; a date missing its day or month is unknown
    parts = raw.split("/")[1:4]
    if len(parts) < 3:
        return None
    try:
        return datetime.date(int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return None


def _parse_skill_release_date(value: str) -> typing.Optional[datetime.date]:
    # Skill pages write "2025-6-09" or "March 5, 2019", event pages sometimes "July 26th, 2024";
    # anything vaguer (like "????-??-??") is unknown
    value = value.strip()
    found_date = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", value)
    if found_date:
        (year, month, day) = found_date.groups()
    else:
        found_date = re.fullmatch(
            r"([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,\s*(\d{4})", value
        )
        if not found_date:
            return None
        (month, day, year) = found_date.groups()
    try:
        return datetime.date(int(year), _parse_month(month), int(day))
    except ValueError:
        return None


def _normalize_smw_title(title: str) -> str:
    title = title.replace("_", " ").strip()
    return title[:1].upper() + title[1:]


def _smw_ask_all(query: str) -> typing.Dict[str, typing.Any]:
    results: typing.Dict[str, typing.Any] = {}
    for offset in range(0, SMW_ASK_LIMIT, SMW_ASK_PAGE):
        page = _smw_ask(f"{query}|limit={SMW_ASK_PAGE}|offset={offset}")
        results.update(page)
        if len(page) < SMW_ASK_PAGE:
            break
    else:
        logging.warn(
            f"SMW query hit {SMW_ASK_LIMIT} results; some may be missing: {query}"
        )
    return results


def get_skill_release_dates() -> SkillReleaseDates:
    with tqdm.tqdm(
        total=2, desc="Fetching Yugipedia skill release dates"
    ) as progress_bar:
        event_starts: typing.Dict[str, typing.List[typing.Optional[datetime.date]]] = {}
        event_ends: typing.Dict[str, typing.List[typing.Optional[datetime.date]]] = {}
        for title, info in _smw_ask_all(
            "[[Category:Yu-Gi-Oh! Duel Links events]][[Start date::+]]|?Start date|?End date"
        ).items():
            printouts = info.get("printouts", {})
            # kept in SMW order, which is what the template indexes by version
            event_starts[_normalize_smw_title(title)] = [
                _smw_raw_to_date(x.get("raw", ""))
                for x in printouts.get("Start date") or []
            ]
            event_ends[_normalize_smw_title(title)] = [
                _smw_raw_to_date(x.get("raw", ""))
                for x in printouts.get("End date") or []
            ]
        progress_bar.update(1)

        character_releases: typing.Dict[str, datetime.date] = {}
        for title, info in _smw_ask_all(
            "[[Category:Yu-Gi-Oh! Duel Links characters]][[Release date::+]]|?Release date"
        ).items():
            dates = info.get("printouts", {}).get("Release date") or []
            date = _smw_raw_to_date(dates[0].get("raw", "")) if dates else None
            if date:
                character_releases[_normalize_smw_title(title)] = date
        progress_bar.update(1)

    return SkillReleaseDates(event_starts, event_ends, character_releases)


def parse_skill(
    batcher: "YugipediaBatcher",
    pageid: int,
    card: Card,
    data: wikitextparser.WikiText,
    release_dates: typing.Optional[SkillReleaseDates] = None,
) -> bool:
    """
    Parse a Duel Links Skill page.
    Returns True if successfully parsed as a DL Skill, False otherwise.
    """
    title = batcher.idsToNames.get(pageid, "Unknown")
    raw_text = str(data)

    # Check for Duel Links Skill template
    templates = [
        x for x in data.templates if x.name.strip().lower() == "duel links skill"
    ]
    if not templates:
        return False

    template = templates[0]

    # --- FILTERING RULES ---

    # Skip NPC-only skills (used_by_npcs parameter exists and has content)
    # Skip NPC-only skills; a skill NPCs use that players can also obtain has releases too
    used_by_npcs = get_table_entry(template, "used_by_npcs")
    player_releases = get_table_entry(template, "releases")
    if used_by_npcs and used_by_npcs.strip() and not (player_releases or "").strip():
        logging.debug(f"Skipping NPC-only skill: {title}")
        return False

    # Skip Rush Duel skills (contain "REQUIREMENT" in uppercase in text)
    text_en = get_table_entry(template, "text") or ""
    if "REQUIREMENT" in text_en:
        logging.debug(f"Skipping Rush Duel skill: {title}")
        return False

    # --- SET CARD TYPE ---
    card.card_type = CardType.SKILL_DL

    # --- SKILL TYPE DETECTION ---
    # Archive skills are in Category:Yu-Gi-Oh! Duel Links Archive Skills
    if "[[Category:Yu-Gi-Oh! Duel Links Archive Skills]]" in raw_text:
        card.skill_type = "Archive"
    else:
        card.skill_type = "Legendary"

    # --- MULTI-LANGUAGE TEXT EXTRACTION ---
    lang_map = {
        Language.ENGLISH: ("name", "text"),
        Language.FRENCH: ("fr_name", "fr_text"),
        Language.GERMAN: ("de_name", "de_text"),
        Language.JAPANESE: ("ja_name", "ja_text"),
    }

    for lang, (name_key, text_key) in lang_map.items():
        name_val = get_table_entry(template, name_key)
        text_val = get_table_entry(template, text_key)

        # English name fallback to page title
        if lang == Language.ENGLISH and not name_val:
            name_val = title

        if text_val:
            # translations often put "<br/>" with no newline after it, which remove_markup drops entirely
            text_val = re.sub(
                r"<\s*br\s*/?\s*>[ \t]*\n?", "\n", text_val, flags=re.IGNORECASE
            )

        if name_val:
            name_clean = _strip_markup(name_val).strip()
            effect_clean = _strip_markup(text_val).strip() if text_val else None

            if lang not in card.text:
                card.text[lang] = CardText(name=name_clean, official=True)
            else:
                card.text[lang].name = name_clean

            if effect_clean:
                card.text[lang].effect = effect_clean

    # --- SUPPORTS (Card names) ---
    supports_raw = get_table_entry(template, "supports")
    if supports_raw:
        # Parse list of card names (can be * prefixed or [[wikilink]] format)
        supports_list = []
        for line in supports_raw.split("\n"):
            line = line.strip()
            if line.startswith("*"):
                line = line[1:].strip()
            # Remove wikilinks
            line = _strip_markup(line).strip()
            if line:
                supports_list.append(line)
        card.supports = supports_list

    # --- SUPPORTS ARCHETYPES / RELATED ARCHETYPES ---
    for param, attr in (
        ("supports_archetypes", "supports_archetypes"),
        ("related_to_archseries", "related_archetypes"),
    ):
        archetypes_raw = get_table_entry(template, param)
        if archetypes_raw:
            archetypes_list = []
            for line in archetypes_raw.split("\n"):
                line = line.strip()
                if line.startswith("*"):
                    line = line[1:].strip()
                line = _strip_markup(line).strip()
                if line:
                    archetypes_list.append(line)
            setattr(card, attr, archetypes_list)
        else:
            setattr(card, attr, [])

    # --- RELEASES PARSING ---
    # Look for {{Duel Links Skill release table}} templates
    release_templates = [
        x
        for x in data.templates
        if "duel links skill release table" in x.name.strip().lower()
    ]

    releases = []
    for rel_templ in release_templates:
        release_type = get_table_entry(rel_templ, "type") or ""
        # First positional argument is usually the character
        character = None
        details = None
        description = None

        # Get positional arguments (wikitextparser may assign numeric names like "1", "2")
        args = [
            a
            for a in rel_templ.arguments
            if a.name is None or a.name.strip() == "" or a.name.strip().isdigit()
        ]
        if len(args) >= 1:
            character = _strip_markup(args[0].value).strip()
        if len(args) >= 2:
            details = _strip_markup(args[1].value).strip()
        if len(args) >= 3:
            # how to obtain it during an event, e.g. "Win 1 Duelist Road Duel(s) against ..."
            description = _strip_markup(args[2].value).strip() or None

        # Also check named parameters
        if not character:
            for arg in rel_templ.arguments:
                if arg.name and arg.name.strip() not in [
                    "type",
                    "release_date",
                    "removal_date",
                    "version",
                ]:
                    character = _strip_markup(arg.value).strip()
                    break

        if character:
            # same lookups as the release table template: explicit dates win,
            # then the event's run (the Nth one for version=N), then the character's release
            release_date = _parse_skill_release_date(
                get_table_entry(rel_templ, "release_date") or ""
            )
            removal_date = _parse_skill_release_date(
                get_table_entry(rel_templ, "removal_date") or ""
            )
            if release_dates:
                release_type_key = release_type.strip().lower()
                if release_type_key == "event" and len(args) >= 2:
                    event = _normalize_smw_title(args[1].value)
                    try:
                        run = (
                            int((get_table_entry(rel_templ, "version") or "1").strip())
                            - 1
                        )
                    except ValueError:
                        run = 0
                    starts = release_dates.event_starts.get(event, [])
                    ends = release_dates.event_ends.get(event, [])
                    if not release_date and 0 <= run < len(starts):
                        release_date = starts[run]
                    if not removal_date and 0 <= run < len(ends):
                        removal_date = ends[run]
                elif (
                    release_type_key in ("level_up", "duel_reward")
                    and args
                    and not release_date
                ):
                    release_date = release_dates.character_releases.get(
                        _normalize_smw_title(args[0].value)
                    )

            release_entry = SkillRelease(
                character=character,
                # the template's switch is case-sensitive, but a few pages still write "Trader"
                type=release_type.strip().lower(),
                details=details,
                description=description,
                release_date=release_date,
                removal_date=removal_date,
            )
            releases.append(release_entry)

    card.releases = releases

    return True


CAT_DL_EVENTS = "Category:Yu-Gi-Oh! Duel Links events"
CAT_DL_CHARACTERS = "Category:Yu-Gi-Oh! Duel Links characters"

NOT_DL_EVENTS = {"Ranked Duels (Duel Links)", "Duel Quiz", "Character Deck Duels"}
NOT_DL_EVENTS_PATTERN = re.compile(r"^Duel World \([^)]+\)$")
"""Pages of the events category that are game modes or Duel Worlds, not events; "Mission Bingo" stays."""

EVENT_NAME_LANGUAGES = {
    "fr_name": Language.FRENCH,
    "de_name": Language.GERMAN,
    "it_name": Language.ITALIAN,
    "pt_name": Language.PORTUGESE,
    "es_name": Language.SPANISH,
    "ja_name": Language.JAPANESE,
}

EVENT_REWARD_KINDS = [
    # checked against the deepest heading first, so "Event Missions > Daily Missions" is daily
    ("daily", "dailyMissions"),
    ("mission", "missions"),
    ("card trader", "cardTraderEx"),
    ("lottery", "lottery"),
    ("treasure box", "treasureBoxes"),
    ("ticket", "cardTickets"),
    ("cumulative", "cumulativeRewards"),
    ("duel reward", "duelRewards"),
    ("completion", "completion"),
    # packs and boxes sold or given during the event, e.g. "D.D. BOX" or "Legendary Duelist Rainbow Pack"
    ("pack", "packs"),
    ("box", "packs"),
]
"""How a reward section is classified, by a word in its heading."""

EVENT_REWARD_HEADINGS = re.compile(
    r"reward|mission|trader|lottery|ticket|box|capsule", re.I
)
"""Headings of an event page that hold rewards, besides "Rewards" itself."""

EVENT_NON_REWARD_HEADINGS = re.compile(r"\bdecks?\b|decklist|\bstory\b|dialogue", re.I)
"""Decklists and story sections may be under a heading that sounds like rewards, but their cards aren't."""

EVENT_SKIPPED_HEADINGS = re.compile(r"\btiles?\b|gallery", re.I)
"""Board tiles aren't wanted, and galleries only hold images."""

DL_RARITIES = {"UR", "SR", "R", "N"}
SET_LIST_DL_RARITIES = {
    "Ultra Rare": "UR",
    "Super Rare": "SR",
    "Rare": "R",
    "Common": "N",
    "Normal": "N",
}

RUSH_DUEL_WORLDS = {"Duel World (SEVENS)", "Duel World (GO RUSH!!)"}

DECKLIST_CARD_PARAMS = re.compile(r"monsters$|^(?:side |extra )?(?:spells|traps)$")


def _get_category_page_titles(
    batcher: "YugipediaBatcher", category: str
) -> typing.Dict[int, str]:
    """The pages of a category, by page ID; its callback only gives IDs, so the titles come from its cache."""
    ids: typing.List[int] = []

    @batcher.getCategoryMembers(category)
    def catMem(members: typing.List[int]):
        ids.extend(members)

    batcher.flushPendingOperations()
    wanted = set(ids)
    titles = {
        x.id: x.name
        for members in batcher.categoryMembersCache.values()
        for x in members
        if x.id in wanted
    }
    return {x: titles.get(x) or batcher.idsToNames.get(x, "") for x in ids}


def _parse_event_periods(value: str) -> typing.List[EventPeriod]:
    """Parses "* February 5, 2018 - February 13, 2018" lines; an unreadable side is unknown."""
    result = []
    for line in _strip_markup(value).split("\n"):
        line = line.strip(" *")
        if not line:
            continue
        # "May 9, 2023 - May 18, 2023", but also "May 9, 2023- May 18, 2023" or with an en dash
        found = re.match(r"(.*?\d)\s*[-–—]\s*([A-Za-z?].*)$", line)
        start, end = found.groups() if found else (line, "")
        result.append(
            EventPeriod(
                start_date=_parse_skill_release_date(start),
                end_date=_parse_skill_release_date(end),
            )
        )
    return result


def get_event_type_runs() -> typing.Dict[str, typing.List[EventPeriod]]:
    """The runs of each event type, like "Tag Duel Tournament", whose page lists its events instead of having dates:
    one run per event of that type, as the page's "List" table ({{#ask: ... [[Event type::...]]}}) shows them.
    """
    result: typing.Dict[str, typing.List[EventPeriod]] = {}
    for info in _smw_ask_all(
        "[[Category:Yu-Gi-Oh! Duel Links events]][[Event type::+]][[Start date::+]]|?Event type|?Start date|?End date"
    ).values():
        printouts = info.get("printouts", {})
        starts = [
            _smw_raw_to_date(x.get("raw", ""))
            for x in printouts.get("Start date") or []
        ]
        ends = [
            _smw_raw_to_date(x.get("raw", "")) for x in printouts.get("End date") or []
        ]
        for event_type in printouts.get("Event type") or []:
            name = _normalize_smw_title(
                event_type.get("fulltext", "")
                if isinstance(event_type, dict)
                else str(event_type)
            )
            for i, start in enumerate(starts):
                result.setdefault(name, []).append(
                    EventPeriod(
                        start_date=start, end_date=ends[i] if i < len(ends) else None
                    )
                )
    for runs in result.values():
        runs.sort(key=lambda x: x.start_date or datetime.date.max)
    return result


def _event_row_when(text: str) -> typing.Dict[str, typing.Any]:
    """When a table row says its reward was available: an exact first day ("June 15, 2019 - June 21, 2019"),
    or only a year when the row is vaguer ("2018 Jul-Aug", "Nov-Dec 2019")."""
    if not text:
        return {}
    exact = re.match(r"\s*([A-Za-z]+ \d{1,2}, \d{4})", text)
    date = _parse_skill_release_date(exact.group(1)) if exact else None
    if date:
        return {"date": date.isoformat(), "availableText": text}
    years = re.findall(r"\b(20\d\d)\b", text)
    if years:
        return {"year": int(years[0]), "availableText": text}
    return {}


def _event_text(raw: str) -> str:
    raw = re.sub(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", "", raw, flags=re.S)
    raw = re.sub(r"\[\[(?:File|Image):[^\]]*\]\]", "", raw)
    raw = re.sub(r"<\s*br\s*/?\s*>", "\n", raw, flags=re.I)
    raw = re.sub(r"<[^>]+>", "", raw)
    return "\n".join(
        x.strip() for x in _strip_markup(raw).split("\n") if x.strip()
    ).strip()


def _event_run_index(
    label: typing.Optional[str], runs: typing.List[EventPeriod]
) -> typing.Optional[int]:
    """Which run a tab like "December 2024", "Mar-Apr 2020" or "2021" is about, if only one run fits.
    A run fits when the months (or the year) the tab names fall within its dates.
    An event that ran once owns every tab that names no other time, like "R Ticket"."""
    if not label:
        return 0 if len(runs) == 1 else None
    ordinal = RUN_ORDINAL.match(label)
    if ordinal:
        index = RUN_ORDINALS[ordinal.group(1).lower()]
        return index if index < len(runs) else None
    years = [int(x) for x in re.findall(r"\b(20\d\d)\b", label)]
    if not years:
        return 0 if len(runs) == 1 else None
    months = [
        i
        for i in range(1, 13)
        if re.search(
            r"\b" + datetime.date(2000, i, 1).strftime("%b"), label, re.IGNORECASE
        )
    ]
    matches = []
    for i, run in enumerate(runs):
        if not run.start_date:
            continue
        start = (run.start_date.year, run.start_date.month)
        end = (run.end_date.year, run.end_date.month) if run.end_date else start
        if months:
            named = [(year, month) for year in years for month in months]
            fits = any(start <= ym <= end for ym in named)
        else:
            fits = any(start[0] <= year <= end[0] for year in years)
        if fits:
            matches.append(i)
    return matches[0] if len(matches) == 1 else None


RUN_ORDINALS = {
    "first": 0,
    "1st": 0,
    "second": 1,
    "2nd": 1,
    "third": 2,
    "3rd": 2,
    "fourth": 3,
    "4th": 3,
}
RUN_ORDINAL = re.compile(r"\s*(" + "|".join(RUN_ORDINALS) + r")\s+run\b", re.I)
"""A heading or table caption that counts runs instead of naming when they were, like "Second run"."""


_RUN_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_RUN_MONTHS = rf"{_RUN_MONTH}(?:\s*[-–/]\s*{_RUN_MONTH})?"
RUN_LABEL = re.compile(
    rf"(?:{_RUN_MONTHS}\s+)?20\d\d(?:\s+{_RUN_MONTHS})?", re.IGNORECASE
)
"""A heading that only names when a run was, like "November 2021", "Mar-Apr 2020" or "2021"."""


def _event_path_run_label(path: typing.List[str]) -> typing.Optional[str]:
    """Some pages put each run's rewards under a heading ("Rewards > November 2021 > Daily Missions")
    instead of a tab, or count them ("Duel Rewards > Second run")."""
    return next(
        (
            x
            for x in reversed(path)
            if RUN_LABEL.fullmatch(x.strip()) or RUN_ORDINAL.match(x)
        ),
        None,
    )


def _event_ref(key: str, found: typing.Optional[Card]) -> typing.Dict[str, typing.Any]:
    """A reference to a card or Skill: its UUID, and its Yugipedia page ID for sites that key on that."""
    if found is None:
        return {}
    return {
        key: str(found.id),
        **(
            {"yugipediaId": found.yugipedia_pages[0].id}
            if found.yugipedia_pages
            else {}
        ),
    }


class _EventLinks:
    """Resolves what an event page links to, and remembers where each card and Skill could be obtained."""

    def __init__(
        self,
        db: Database,
        character_pages: typing.Set[str],
        dl_card_pages: typing.Set[str],
        dl_rush_pages: typing.AbstractSet[str] = frozenset(),
    ) -> None:
        self.db = db
        self.character_pages = character_pages
        self.dl_card_pages = dl_card_pages
        self.dl_rush_pages = dl_rush_pages
        self.cards: typing.Dict[str, typing.Dict[str, typing.Any]] = {}
        self.skills: typing.Dict[str, typing.Dict[str, typing.Any]] = {}

    def _dl_card(
        self, page: str, label: typing.Optional[str]
    ) -> typing.Tuple[str, typing.Optional[Card]]:
        """The card a "(Duel Links)" page is about, and its name.
        A page title can't have "#", so "Darkfire Soldier #1" is at "Darkfire Soldier 1 (Duel Links)"
        and only the link's text names the card."""
        name = get_dl_row_card_name(page)
        found = find_set_card_by_name(self.db, name)
        label = _strip_markup(label or "").strip()
        if not found and label:
            found = find_set_card_by_name(self.db, label)
        if found and Language.ENGLISH in found.text:
            name = found.text[Language.ENGLISH].name
        return name, found

    def resolve(
        self,
        page: str,
        quoted: bool,
        in_deck: bool = False,
        label: typing.Optional[str] = None,
    ) -> typing.Optional[typing.Tuple[str, str, typing.Optional[Card]]]:
        """Returns ("card" or "skill", name, the card or Skill if known).
        Duel Links card pages are the authority: "KC Cup (Duel Links)" or a character's page isn't a card.
        """
        page = _normalize_smw_title(page)
        if DL_RUSH_SUFFIX in page or page in self.dl_rush_pages:
            # a Rush Duel card is never the OCG/TCG card that shares its name;
            # Rush-only cards are at "Name (Duel Links)" like any Duel Links only card
            return ("rush", get_dl_row_card_name(page), None)
        if page in self.dl_card_pages or (
            # a Decklist only lists cards, even when it links a character's page by mistake
            in_deck
            and re.search(r"\(Duel Links[^)]*\)$", page)
        ):
            return ("card", *self._dl_card(page, label))
        if page in self.character_pages:
            return None
        if re.search(r"\(Duel Links[^)]*\)$", page):
            # a card's Duel Links page often isn't written yet, so it's in no category,
            # but '"[[Speedroid Wheel (Duel Links)|Speedroid Wheel]]"' still quotes that card
            name, found = self._dl_card(page, label) if quoted else ("", None)
            if found and found.card_type != CardType.SKILL_DL:
                return ("card", name, found)
            return None
        found = self.db.cards_by_yugipedia_name.get(page)
        if found and found.card_type == CardType.SKILL_DL:
            return ("skill", found.text[Language.ENGLISH].name, found)
        if found and quoted:
            return ("card", found.text[Language.ENGLISH].name, found)
        return None

    def cell(self, raw: str) -> typing.Dict[str, typing.Any]:
        cards = []
        skills = []
        for m in re.finditer(
            r'(?:(\d+)\s*(?:x\s*)?)?(["“”]?)\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]["“”]?(?:\s*\(([^()\[\]]{1,20})\))?',
            raw,
        ):
            quantity, quote, page, label, paren = m.groups()
            resolved = self.resolve(page, bool(quote), label=label)
            if not resolved:
                continue
            kind, name, found = resolved
            if kind == "skill":
                skills.append({"name": name, **_event_ref("skill", found)})
                continue
            paren = (paren or "").strip()
            cards.append(
                {
                    "name": name,
                    **_event_ref("card", found),
                    **({"rushDuel": True} if kind == "rush" else {}),
                    **({"quantity": int(quantity)} if quantity else {}),
                    **({"rarity": paren} if paren in DL_RARITIES else {}),
                    **(
                        {"variant": paren} if paren and paren not in DL_RARITIES else {}
                    ),
                }
            )
        return {
            "text": _event_text(raw),
            **({"cards": cards} if cards else {}),
            **({"skills": skills} if skills else {}),
        }

    def note_obtainable(
        self,
        cell: typing.Dict[str, typing.Any],
        how: typing.Dict[str, typing.Any],
    ):
        for card in cell.get("cards", []):
            key = card.get("card") or card["name"]
            entry = self.cards.setdefault(
                key,
                {
                    "name": card["name"],
                    **({"card": card["card"]} if "card" in card else {}),
                    **(
                        {"yugipediaId": card["yugipediaId"]}
                        if "yugipediaId" in card
                        else {}
                    ),
                    **({"rushDuel": True} if card.get("rushDuel") else {}),
                    "obtainedVia": [],
                },
            )
            # Duel Rewards tables give the rarity in their first column instead
            rarity = card.get("rarity") or (
                how.get("requirement")
                if how.get("requirement") in DL_RARITIES
                else None
            )
            via = {**how, **({"rarity": rarity} if rarity else {})}
            if via not in entry["obtainedVia"]:
                entry["obtainedVia"].append(via)
        for skill in cell.get("skills", []):
            key = skill.get("skill") or skill["name"]
            entry = self.skills.setdefault(
                key,
                {
                    "name": skill["name"],
                    **({"skill": skill["skill"]} if "skill" in skill else {}),
                    **(
                        {"yugipediaId": skill["yugipediaId"]}
                        if "yugipediaId" in skill
                        else {}
                    ),
                    "obtainedVia": [],
                },
            )
            if how not in entry["obtainedVia"]:
                entry["obtainedVia"].append(how)


def _event_headings(
    raw: str,
) -> typing.List[typing.Tuple[typing.List[str], int, int]]:
    """Every heading as (its path of titles, where its own text starts, where it ends)."""
    result = []
    path: typing.List[str] = []
    found = list(re.finditer(r"^(={2,6})(.*?)(=+)\s*$", raw, re.M))
    for i, m in enumerate(found):
        # "== Event Missions ===" is a level 2 heading, like MediaWiki reads it
        level = min(len(m.group(1)), len(m.group(3)))
        path = path[: level - 2] + [m.group(2).strip(" =")]
        end = found[i + 1].start() if i + 1 < len(found) else len(raw)
        result.append((list(path), m.end(), end))
    return result


def _split_tabber(raw: str) -> typing.List[typing.Tuple[typing.Optional[str], str]]:
    """Splits <tabber> tabs ("December 2024=...|-|September 2025=...") into (label, text)."""
    result: typing.List[typing.Tuple[typing.Optional[str], str]] = []
    pos = 0
    for m in re.finditer(r"<tabber>(.*?)</tabber>", raw, re.S):
        result.append((None, raw[pos : m.start()]))
        for tab in re.split(r"^\s*\|-\|\s*", m.group(1), flags=re.M):
            label, sep, text = tab.partition("=")
            if sep and "\n" not in label.strip() and "{|" not in label:
                result.append((label.strip() or None, text))
            elif tab.strip():
                result.append((None, tab))
        pos = m.end()
    result.append((None, raw[pos:]))
    return [(label, text) for label, text in result if text.strip()]


def _parse_event_tables(
    raw: str, links: _EventLinks
) -> typing.Tuple[typing.List[typing.Dict[str, typing.Any]], typing.List[str]]:
    """Returns (the tables, the notes around them)."""
    parsed = wikitextparser.parse(raw)
    tables = []
    for table in parsed.tables:
        if table.nesting_level > 0:  # nested tables are read as part of their parent
            continue
        try:
            rows = table.cells(span=True)
        except Exception:
            logging.warning("Unreadable table on an event page; skipped it")
            continue
        columns: typing.List[str] = []
        # a row shorter than the others comes back padded with None
        if rows and rows[0] and all(c is None or c.is_header for c in rows[0]):
            columns = [_event_text(c.value) if c else "" for c in rows.pop(0)]
        out_rows = [
            [links.cell(c.value if c else "") for c in row]
            for row in rows
            if any(c is not None for c in row)
        ]
        if not out_rows:
            continue
        tables.append(
            {
                **(
                    {"caption": _event_text(table.caption)}
                    if table.caption and _event_text(table.caption)
                    else {}
                ),
                **({"columns": columns} if any(columns) else {}),
                "rows": out_rows,
            }
        )
    outside = raw
    for table in parsed.tables:
        if table.nesting_level == 0:
            outside = outside.replace(table.string, "\n")
    # a {{Set list}} is a list of cards to choose from, e.g. for a Card Ticket
    for template in parsed.templates:
        if template.name.strip().lower() != "set list":
            continue
        # a row is "Card (Duel Links); Super Rare //@Debut::Feb 2019"
        rows = [
            [
                links.cell(
                    '"[['
                    + strip_invisible_chars(line.split(";")[0].split("//")[0]).strip()
                    + "|"
                    + get_dl_row_card_name(line)
                    + ']]"'
                    + (
                        " (" + SET_LIST_DL_RARITIES[rarity] + ")"
                        if rarity in SET_LIST_DL_RARITIES
                        else ""
                    )
                )
            ]
            for arg in template.arguments
            if arg.positional
            for line in arg.value.split("\n")
            if line.split(";")[0].split("//")[0].strip()
            for rarity in [line.split("//")[0].partition(";")[2].strip()]
        ]
        if rows:
            rarities = (get_table_entry(template, "rarities") or "").strip()
            tables.append(
                {
                    **({"caption": rarities} if rarities else {}),
                    "columns": ["Card"],
                    "rows": rows,
                }
            )
        outside = outside.replace(template.string, "\n")
    outside = re.sub(r"\{\{\s*Decklist.*?\n\}\}", "", outside, flags=re.S | re.I)
    notes = [
        x
        for x in _event_text(outside).split("\n")
        # leftovers of a <tabber> that headings cut in pieces
        if x and not re.match(r"\|-\||.*=$", x)
    ]
    return tables, notes


def _event_reward_kind(path: typing.List[str]) -> str:
    for title in reversed(path):
        for word, kind in EVENT_REWARD_KINDS:
            if word in title.lower():
                return kind
    return "other"


_EventRewardPart = typing.Tuple[
    typing.Optional[str],
    typing.Optional[int],
    typing.List[typing.Dict[str, typing.Any]],
    typing.List[str],
]
"""Rewards of one run in a section: (its tab or heading, which run, its tables, its notes)."""


def _split_event_caption_runs(
    label: typing.Optional[str],
    run_index: typing.Optional[int],
    tables: typing.List[typing.Dict[str, typing.Any]],
    notes: typing.List[str],
    runs: typing.List[EventPeriod],
) -> typing.List[_EventRewardPart]:
    """Some pages tell runs apart by their tables' captions ("First run", "Second run") instead of a tab or heading:
    each of those tables is about its own run."""
    parts: typing.List[_EventRewardPart] = [(label, run_index, [], notes)]
    for table in tables:
        caption = table.get("caption", "")
        index = (
            _event_run_index(caption, runs)
            if run_index is None and RUN_ORDINAL.match(caption)
            else None
        )
        if index is None:
            parts[0][2].append(table)
        else:
            parts.append((caption, index, [table], []))
    return [x for x in parts if x[2] or x[3]]


def _parse_event_rewards(
    raw: str, runs: typing.List[EventPeriod], links: _EventLinks
) -> typing.List[typing.Dict[str, typing.Any]]:
    result = []
    for path, start, end in _event_headings(raw):
        is_reward = [
            x.lower() == "rewards" or bool(EVENT_REWARD_HEADINGS.search(x))
            for x in path
        ]
        # rewards are often a level below "Event Details" ("Event Details > Duel Rewards")
        if not (
            is_reward[0]
            or (
                any(is_reward)
                and not any(EVENT_NON_REWARD_HEADINGS.search(x) for x in path)
            )
        ):
            continue
        if any(EVENT_SKIPPED_HEADINGS.search(x) for x in path):
            continue
        kind = _event_reward_kind(path)
        path_label = _event_path_run_label(path)
        parts: typing.List[_EventRewardPart] = []
        for label, text in _split_tabber(raw[start:end]):
            tables, notes = _parse_event_tables(text, links)
            if not tables and not notes:
                continue
            run_index = _event_run_index(label, runs)
            if run_index is None and path_label:
                run_index = _event_run_index(path_label, runs)
            # a tab's own label is kept, e.g. a ticket's tab under "November 2021"
            label = label or path_label
            parts.extend(
                _split_event_caption_runs(label, run_index, tables, notes, runs)
            )
        # below another heading, a section without cards is rarely about rewards,
        # e.g. the board moves of "Event details > Duel Missions"
        if not is_reward[0] and not any(
            "cards" in cell or "skills" in cell
            for _, _, tables, _ in parts
            for table in tables
            for row in table["rows"]
            for cell in row
        ):
            continue
        for label, run_index, tables, notes in parts:
            how = {
                "kind": kind,
                **({"run": label} if label else {}),
                **({"runIndex": run_index} if run_index is not None else {}),
            }
            for table in tables:
                columns = table.get("columns", [])
                # a column saying when each row's reward was available ("Addition date", "Date", "Period")
                when_col = next(
                    (
                        i
                        for i, c in enumerate(columns)
                        if re.search(r"\b(date|period|addition|added)\b", c, re.I)
                        and not re.search(r"remov", c, re.I)
                    ),
                    None,
                )
                removed_col = next(
                    (i for i, c in enumerate(columns) if re.search(r"remov", c, re.I)),
                    None,
                )
                for row in table["rows"]:
                    when = (
                        _event_row_when(row[when_col]["text"])
                        if when_col is not None and when_col < len(row)
                        else {}
                    )
                    removed = (
                        row[removed_col]["text"]
                        if removed_col is not None and removed_col < len(row)
                        else ""
                    )
                    for i, cell in enumerate(row):
                        # the first column says what earns the reward (a mission, a point total, a round...)
                        requirement = (
                            row[0]["text"] if i > 0 and row[0]["text"] else None
                        )
                        links.note_obtainable(
                            cell,
                            {
                                **how,
                                **({"requirement": requirement} if requirement else {}),
                                **when,
                                **({"removedText": removed} if removed else {}),
                            },
                        )
            result.append(
                {
                    "kind": kind,
                    "path": path,
                    **({"run": label} if label else {}),
                    **({"runIndex": run_index} if run_index is not None else {}),
                    **({"notes": notes} if notes else {}),
                    **({"tables": tables} if tables else {}),
                }
            )
    return result


def _parse_event_decks(
    raw: str, data: wikitextparser.WikiText, links: _EventLinks
) -> typing.List[typing.Dict[str, typing.Any]]:
    headings = _event_headings(raw)
    result = []
    for template in data.templates:
        if template.name.strip().lower() != "decklist":
            continue
        pos = template.span[0]
        path = next((p for p, start, end in reversed(headings) if start <= pos), [])
        cards = []
        for arg in template.arguments:
            category = arg.name.strip().lower()
            if not DECKLIST_CARD_PARAMS.search(category):
                continue
            for line in arg.value.split("\n"):
                m = re.match(
                    r"\s*\*\s*\[\[([^\]|]+)(?:\|([^\]]*))?\]\]\s*(?:x\s*(\d+))?", line
                )
                if not m:
                    continue
                resolved = links.resolve(
                    m.group(1), True, in_deck=True, label=m.group(2)
                )
                name = resolved[1] if resolved else _strip_markup(m.group(1)).strip()
                found = resolved[2] if resolved and resolved[0] == "card" else None
                cards.append(
                    {
                        "name": name,
                        **_event_ref("card", found),
                        **(
                            {"rushDuel": True}
                            if resolved and resolved[0] == "rush"
                            else {}
                        ),
                        "count": int(m.group(3) or 1),
                        "category": category,
                    }
                )
        skill_raw = get_table_entry(template, "skill") or ""
        skill = None
        skill_link = re.search(r"\[\[([^\]|]+)", skill_raw)
        if skill_link:
            resolved = links.resolve(skill_link.group(1), False)
            skill = (
                {"name": resolved[1], **_event_ref("skill", resolved[2])}
                if resolved and resolved[0] == "skill" and resolved[2]
                else {"name": _strip_markup(skill_raw).strip()}
            )
        owner = (get_table_entry(template, "owner_name") or "").strip() or re.sub(
            r"\s*\(Duel Links\)$",
            "",
            _strip_markup(get_table_entry(template, "owner") or "").strip(),
        )
        name = _strip_markup(get_table_entry(template, "name") or "").strip()
        if not cards:
            continue
        result.append(
            {
                **({"path": path} if path else {}),
                **({"name": name} if name else {}),
                **({"owner": owner} if owner else {}),
                **({"skill": skill} if skill else {}),
                "cards": cards,
            }
        )
    return result


def parse_event(
    db: Database,
    batcher: "YugipediaBatcher",
    pageid: int,
    title: str,
    event: Event,
    raw: str,
    character_pages: typing.Set[str],
    dl_card_pages: typing.Set[str],
    dl_rush_pages: typing.AbstractSet[str] = frozenset(),
    event_type_runs: typing.Mapping[str, typing.List[EventPeriod]] = {},
) -> bool:
    data = wikitextparser.parse(raw)
    infoboxes = [
        x
        for x in data.templates
        if x.name.strip().lower() == "infobox duel links event"
    ]
    if not infoboxes:
        logging.warning(f"Found Duel Links event without infobox: {title}")
        return False
    infobox = infoboxes[0]

    def param(name: str) -> str:
        return (get_table_entry(infobox, name) or "").strip()

    event.name = {
        Language.ENGLISH: _strip_markup(
            param("en_name") or param("name") or title
        ).strip()
    }
    for key, lang in EVENT_NAME_LANGUAGES.items():
        if param(key):
            event.name[lang] = _strip_markup(param(key)).strip()
    event.event_type = _strip_markup(param("type")).strip() or None
    event.duel_worlds = [
        x.strip(" *")
        for x in _strip_markup(param("duel_world")).split("\n")
        if x.strip(" *")
    ]
    # every Gate Event of these worlds is a Rush Duel event; mixed events only flag their Rush cards
    event.rush_duel = bool(event.duel_worlds) and all(
        x in RUSH_DUEL_WORLDS for x in event.duel_worlds
    )
    event.runs = _parse_event_periods(param("event_dates"))
    if not event.runs:
        # an event type's page has no dates of its own: it ran whenever one of its events did
        event.runs = [*event_type_runs.get(_normalize_smw_title(title), [])]
    event.card_trader_ex_dates = _parse_event_periods(
        param("ctex_dates") or param("ct_ex_dates")
    )
    event.lottery_dates = _parse_event_periods(param("lottery_dates"))

    links = _EventLinks(db, character_pages, dl_card_pages, dl_rush_pages)
    event.rewards = _parse_event_rewards(raw, event.runs, links)
    event.decks = _parse_event_decks(raw, data, links)
    event.cards = list(links.cards.values())
    event.skills = list(links.skills.values())
    event.yugipedia = ExternalIdPair(title, pageid)

    image = _strip_markup(param("image")).strip()
    if image:

        @batcher.getImageURL("File:" + image)
        def onGetImage(url: str):
            event.image = url

    return True


CAT_VG_NO_COUNTERPART = "Category:Video game cards with no OCG/TCG counterpart"
CAT_RUSH_CARDS = "Category:Rush Duel cards"
DL_ACTION_CARD_TEXT = re.compile(r"\s*Dueltain Meter\s*:\s*\d+\s*%", re.IGNORECASE)


def parse_dl_only_card(
    db: Database,
    batcher: "YugipediaBatcher",
    pageid: int,
    title: str,
    raw: str,
    rush_titles: typing.Set[str],
) -> typing.Tuple[str, typing.Optional[Card]]:
    """Makes a card of a {{Duel Links card}} page that has no OCG/TCG counterpart.
    Returns ("card", it), or why there's none: "rush" (Rush Duel cards are left out),
    "known" (a card of that name is in the database already, like most Tokens) or "invalid".
    """
    tables = [
        x
        for x in wikitextparser.parse(raw).templates
        if x.name.strip().lower() == "duel links card"
    ]
    if not tables:
        return ("invalid", None)
    table = tables[0]

    def param(name: str) -> str:
        return (get_table_entry(table, name) or "").strip()

    # a page title can't have "#" or "[", so "Jinzo #7.7" names itself
    name = _strip_markup(param("name")).strip() or get_dl_row_card_name(title)
    text = param("text")
    # Rush Duel cards are here too, as "Name (Duel Links)": their page without the suffix is a Rush Duel card.
    # "main" can't tell: "Pierce! (Action Card)" names the Rush Duel card "Pierce!" as its main page
    if (
        DL_RUSH_SUFFIX in title
        or "[REQUIREMENT]" in text
        or get_dl_row_card_name(title) in rush_titles
        or name in rush_titles
        or param("main").endswith("(Rush Duel)")
    ):
        return ("rush", None)
    known = find_set_card_by_name(db, name)
    if known and not known.duel_links_only:
        return ("known", known)
    if known and pageid not in [x.id for x in known.yugipedia_pages or []]:
        logging.warning(f"Two Duel Links only cards are named {name}: {title}")
        return ("invalid", None)

    typeline = [x.strip() for x in param("types").split("/") if x.strip()]
    card_type_param = param("card_type").lower()
    if card_type_param in {"spell", "trap"}:
        card_type = CardType(card_type_param)
    elif "Token" in typeline:
        card_type = CardType.TOKEN
    elif typeline:
        card_type = CardType.MONSTER
    else:
        logging.warning(f"Duel Links only card of unknown type: {title}")
        return ("invalid", None)

    card = db.cards_by_yugipedia_id.get(pageid) or Card(
        id=uuid.uuid4(), card_type=card_type
    )
    card.card_type = card_type
    card.duel_links_only = True
    card.text = {}
    for locale, key in LOCALES.items():
        lang = Language.normalize(key)
        if lang in card.text:
            continue
        value = name if not locale else _strip_markup(param(locale + "_name")).strip()
        if not value:
            continue
        card.text[lang] = CardText(name=value)
        effect = param(locale + "_text" if locale else "text")
        if effect:
            # "<br />" ends a line, and remove_markup drops it when no newline follows
            effect = re.sub(r"<\s*br\s*/?\s*>[ \t]*\n?", "\n", effect, flags=re.I)
            card.text[lang].effect = _strip_markup(effect).strip()

    card.attribute = None
    card.monster_card_types = None
    card.type = None
    card.classifications = None
    card.abilities = None
    card.level = card.rank = card.scale = None
    card.atk = card.def_ = None
    card.link_arrows = None
    card.subcategory = None
    if card_type in {CardType.MONSTER, CardType.TOKEN}:
        attribute = param("attribute").lower()
        if attribute in Attribute._value2member_map_:
            card.attribute = Attribute(attribute)
        card.monster_card_types = [
            v for k, v in MONSTER_CARD_TYPES.items() if k in typeline
        ]
        card.type = next((v for k, v in TYPES.items() if k in typeline), None)
        card.classifications = [v for k, v in CLASSIFICATIONS.items() if k in typeline]
        card.abilities = [v for k, v in ABILITIES.items() if k in typeline]
        for key in ("level", "rank", "pendulum_scale"):
            if re.fullmatch(r"\d+", param(key)):
                setattr(
                    card, "scale" if key == "pendulum_scale" else key, int(param(key))
                )
        for key in ("atk", "def"):
            value = param(key)
            stat = (
                "?"
                if value in MYSTERY_ATK_DEFS
                else int(value)
                if re.fullmatch(r"\d+", value)
                else None
            )
            setattr(card, "def_" if key == "def" else key, stat)
        arrows = [
            x.lower().replace("-", "").strip() for x in param("link_arrows").split(",")
        ]
        card.link_arrows = [
            LinkArrow(x) for x in arrows if x in LinkArrow._value2member_map_
        ] or None
    else:
        subcategory = param("property").lower().replace("-", "")
        if subcategory in SubCategory._value2member_map_:
            card.subcategory = SubCategory(subcategory)

    rarity = SET_LIST_DL_RARITIES.get(param("rarity"), param("rarity")).lower()
    card.duel_links_rarity = (
        VideoGameRaity(rarity) if rarity in VideoGameRaity._value2member_map_ else None
    )
    card.duel_links_number = (
        int(param("number")) if re.fullmatch(r"\d+", param("number")) else None
    )
    # no category or parameter tells an Action Card: only its text does, as every one starts with
    # "Dueltain Meter: N% or above" (its image name or an "(Action Card)" title only sometimes say so)
    card.duel_links_action_card = card_type == CardType.SPELL and bool(
        DL_ACTION_CARD_TEXT.match(_strip_markup(text))
    )
    # its Duel Links status, like "Limited 2": the Forbidden & Limited Lists only name cards that have a counterpart
    status = BANLIST_STR_TO_LEGALITY.get(param("status").lower().replace(" ", "_"))
    if status:
        card.legality[Format.DUELLINKS] = CardLegality(legality=status)
    else:
        card.legality.pop(Format.DUELLINKS, None)

    image = (param("image") or param("ja_image")).split("\n")[0].split(";")[-1].strip()
    if image:
        if not card.images:
            card.images = [CardImage(id=uuid.uuid4())]

        @batcher.getImageURL("File:" + image)
        def onGetImage(url: str):
            card.images[0].card_art = url
            card.images[0].last_checked = datetime.datetime.now()

    card.yugipedia_pages = [ExternalIdPair(title, pageid)]
    return ("card", card)


def canonicalize_skill_archetypes(db: Database):
    """Skill pages sometimes name an archetype by a title that redirects to its page,
    like "True King" for "True Draco" or "Assault Mode" for "/Assault Mode".
    Such a name is replaced by the series it redirects to, only when it matches no series itself
    ("Stardust" redirects to a card, but is a series of its own)."""
    series_names = {
        name
        for series in db.series
        for name in [
            *([series.yugipedia.name] if series.yugipedia else []),
            *(
                [series.name[Language.ENGLISH]]
                if Language.ENGLISH in series.name
                else []
            ),
        ]
    }
    unknown = sorted(
        {
            name
            for skill in db.skills
            for name in [*skill.supports_archetypes, *skill.related_archetypes]
            if name not in series_names
        }
    )
    renames: typing.Dict[str, str] = {}
    for i in range(0, len(unknown), 50):
        query = make_request(
            {"action": "query", "titles": "|".join(unknown[i : i + 50])}
        ).json()["query"]
        normalized = {x["from"]: x["to"] for x in query.get("normalized") or []}
        redirects = {x["from"]: x["to"] for x in query.get("redirects") or []}
        for name in unknown[i : i + 50]:
            target = redirects.get(normalized.get(name, name))
            if target in series_names:
                renames[name] = target
    for skill in db.skills:
        # dict.fromkeys keeps the order and drops a name that now appears twice
        skill.supports_archetypes = [
            *dict.fromkeys(renames.get(x, x) for x in skill.supports_archetypes)
        ]
        skill.related_archetypes = [
            *dict.fromkeys(renames.get(x, x) for x in skill.related_archetypes)
        ]


def _event_key(name: str) -> str:
    """How Skill pages and event pages can both write an event's name.
    Skill pages put "Event: " in front, and Raid Duels are "Raid Duel - X", "Raid Duel: X" or "RAID DUEL: X".
    """
    name = _normalize_smw_title(name)
    name = re.sub(r"^Event:\s*", "", name)
    name = re.sub(r"^raid duel\s*[:\-]?\s*", "raid duel ", name, flags=re.IGNORECASE)
    return name.lower()


def link_skills_to_events(db: Database):
    """Points each event release of a Skill at its :class:`Event`."""
    by_key: typing.Dict[str, Event] = {}
    for event in db.events:
        for name in [
            *([event.yugipedia.name] if event.yugipedia else []),
            *([event.name[Language.ENGLISH]] if Language.ENGLISH in event.name else []),
        ]:
            by_key.setdefault(_event_key(name), event)
    # Skill pages sometimes name an event by an old title that now redirects to it
    unknown = sorted(
        {
            _normalize_smw_title(release.details)
            for skill in db.skills
            for release in skill.releases
            if release.type == "event"
            and release.details
            and _event_key(release.details) not in by_key
        }
    )
    for i in range(0, len(unknown), 50):
        query = make_request(
            {"action": "query", "titles": "|".join(unknown[i : i + 50])}
        ).json()["query"]
        for redirect in query.get("redirects") or []:
            if _event_key(redirect["to"]) in by_key:
                by_key[_event_key(redirect["from"])] = by_key[
                    _event_key(redirect["to"])
                ]
    for skill in db.skills:
        for release in skill.releases:
            event = (
                by_key.get(_event_key(release.details))
                if release.type == "event" and release.details
                else None
            )
            release.event = event.id if event else None


def link_cards_to_events(db: Database):
    """Lists on each card the events it could be obtained in, and fills a missing Duel Links rarity
    when every reward of every event agrees on it. NPC Decks don't count: their cards weren't obtainable.
    """
    for card in db.cards:
        card.duel_links_events = []
    rarities: typing.Dict[uuid.UUID, typing.Set[str]] = {}
    for event in db.events:
        for entry in event.cards:
            card = (
                db.cards_by_id.get(uuid.UUID(entry["card"]))
                if "card" in entry
                else None
            )
            if card is None or entry.get("rushDuel"):
                continue
            # a row's own date ("Addition date", "Period") beats the start of the run it's in
            dates = sorted(
                [via["date"] for via in entry["obtainedVia"] if "date" in via]
                + [
                    event.runs[via["runIndex"]].start_date.isoformat()
                    for via in entry["obtainedVia"]
                    if "date" not in via
                    and "runIndex" in via
                    and via["runIndex"] < len(event.runs)
                    and event.runs[via["runIndex"]].start_date
                ]
            )
            years = sorted(via["year"] for via in entry["obtainedVia"] if "year" in via)
            ways = []
            for via in entry["obtainedVia"]:
                way = {
                    "kind": via["kind"],
                    **({"run": via["run"]} if "run" in via else {}),
                }
                if way not in ways:
                    ways.append(way)
            card.duel_links_events.append(
                {
                    "event": str(event.id),
                    **({"date": dates[0]} if dates else {}),
                    # only the year is known, e.g. a Card Ticket choice added "2018 Jul-Aug"
                    **({"year": years[0]} if years and not dates else {}),
                    "via": ways,
                }
            )
            rarities.setdefault(card.id, set()).update(
                via["rarity"] for via in entry["obtainedVia"] if "rarity" in via
            )
    for card in db.cards:
        card.duel_links_events.sort(
            key=lambda x: (x.get("date") or str(x.get("year", 9999)), x["event"])
        )
        found = rarities.get(card.id, set())
        if card.duel_links_rarity is None and len(found) == 1:
            card.duel_links_rarity = VideoGameRaity(found.pop().lower())


def report_event_run_coverage(db: Database):
    """Logs, for events that ran more than once, the reward sections and obtentions whose run is unknown,
    so pages to fix on Yugipedia can be found."""
    totals = [0, 0, 0, 0]
    for event in sorted(db.events, key=lambda x: x.name.get(Language.ENGLISH, "")):
        if len(event.runs) < 2:
            continue
        sections = [x for x in event.rewards if x.get("tables")]
        ways = [
            via
            for entry in [*event.cards, *event.skills]
            for via in entry["obtainedVia"]
        ]
        counts = [
            sum(1 for x in sections if "runIndex" in x),
            len(sections),
            sum(1 for x in ways if "runIndex" in x),
            len(ways),
        ]
        totals = [a + b for a, b in zip(totals, counts)]
        if counts[0] < counts[1]:
            logging.info(
                f"Duel Links event runs: {event.name.get(Language.ENGLISH)}: "
                f"{counts[0]}/{counts[1]} reward sections and {counts[2]}/{counts[3]} obtentions have a run"
            )
    _ci_annotation(
        "notice",
        "Duel Links event runs",
        f"events that ran more than once: {totals[0]}/{totals[1]} reward sections "
        f"and {totals[2]}/{totals[3]} obtentions have a run",
    )


def get_changelog(
    batcher: "YugipediaBatcher", since: datetime.datetime
) -> typing.Iterable[ChangelogEntry]:
    query = {
        "action": "query",
        "list": "recentchanges",
        "rcend": since.isoformat(),
        "rclimit": "max",
        "rcnamespace": "0|6|14|3006|3010|3024",  # main (cards/sets/series) + file (image URL invalidation) + category (new set/series added) + Set Card Lists (card added to a set) + Card Errata + Set Card Galleries (images added to a set)
        "rcprop": "title|ids|type",
    }

    for results in paginate_query(query):
        for result in results["recentchanges"]:
            batcher.removeFromCache(result["title"])
            batcher.removeFromCache(result["pageid"])
            yield ChangelogEntry(
                result["pageid"], result["title"], ChangeType(result["type"])
            )


def get_changes(
    batcher: "YugipediaBatcher",
    relevant_pages: typing.Iterable[int],
    relevant_cats: typing.Iterable[str],
    changelog: typing.Iterable[ChangelogEntry],
) -> typing.Iterable[int]:
    """
    Finds recent changes.
    Returns any cards changed or newly created.
    """
    changed_cards: typing.List[int] = []

    card_ids = set(relevant_pages)
    pages_to_catcheck: typing.List[ChangelogEntry] = []
    for change in changelog:
        if change.id in card_ids:
            changed_cards.append(change.id)
        elif (
            change.type == ChangeType.CATEGORIZE or change.type == ChangeType.NEW
        ) and not change.name.startswith("Category:"):
            pages_to_catcheck.append(change)

    new_cards: typing.Set[int] = {x for x in changed_cards}

    for entry in pages_to_catcheck:

        def do(entry: ChangelogEntry):
            @batcher.getPageCategories(entry.id)
            def onGetCats(cats: typing.List[int]):
                for cat in relevant_cats:
                    if batcher.namesToIDs[cat] in cats:
                        if all(
                            x.id != entry.id
                            for x in batcher.categoryMembersCache[
                                batcher.namesToIDs[cat]
                            ]
                        ):
                            batcher.categoryMembersCache[
                                batcher.namesToIDs[cat]
                            ].append(
                                CategoryMember(
                                    id=entry.id,
                                    name=entry.name,
                                    type=CategoryMemberType.PAGE,
                                )
                            )
                        new_cards.add(entry.id)

        do(entry)

    batcher.flushPendingOperations()
    return new_cards


T = typing.TypeVar("T")


def get_table_entry(
    table: wikitextparser.Template, key: str, default: T = None
) -> typing.Union[str, T]:
    try:
        arg = next(iter([x for x in table.arguments if x.name.strip() == key]))
        return arg.value
    except StopIteration:
        return default


LOCALES = {
    "": "en",
    "en": "en",
    "na": "en",
    "eu": "en",
    "oc": "en",
    "au": "en",
    "fr": "fr",
    "fc": "fr",
    "de": "de",
    "it": "it",
    "pt": "pt",
    "es": "es",
    "sp": "es",
    "jp": "ja",
    "ja": "ja",
    "ko": "ko",
    "kr": "ko",
    "tc": "zh-TW",
    "sc": "zh-CN",
    "ae": "ae",
}

LOCALES_FULL = {
    "English": "en",
    "French": "fr",
    "German": "de",
    "Italian": "it",
    "Portugese": "pt",
    "Spanish": "es",
    "Japanese": "ja",
    "Korean": "ko",
    "Traditional Chinese": "zh-TW",
    "Simplified Chinese": "zh-CN",
    "Asian English": "ae",
    "Asian-English": "ae",
}

MONSTER_CARD_TYPES = {
    "Ritual": MonsterCardType.RITUAL,
    "Fusion": MonsterCardType.FUSION,
    "Synchro": MonsterCardType.SYNCHRO,
    "Xyz": MonsterCardType.XYZ,
    "Pendulum": MonsterCardType.PENDULUM,
    "Link": MonsterCardType.LINK,
}
TYPES = {
    "Beast-Warrior": Race.BEASTWARRIOR,
    "Zombie": Race.ZOMBIE,
    "Fiend": Race.FIEND,
    "Dinosaur": Race.DINOSAUR,
    "Dragon": Race.DRAGON,
    "Beast": Race.BEAST,
    "Illusion": Race.ILLUSION,
    "Insect": Race.INSECT,
    "Winged Beast": Race.WINGEDBEAST,
    "Warrior": Race.WARRIOR,
    "Sea Serpent": Race.SEASERPENT,
    "Aqua": Race.AQUA,
    "Pyro": Race.PYRO,
    "Thunder": Race.THUNDER,
    "Spellcaster": Race.SPELLCASTER,
    "Plant": Race.PLANT,
    "Rock": Race.ROCK,
    "Reptile": Race.REPTILE,
    "Fairy": Race.FAIRY,
    "Fish": Race.FISH,
    "Machine": Race.MACHINE,
    "Divine-Beast": Race.DIVINEBEAST,
    "Psychic": Race.PSYCHIC,
    "Creator God": Race.CREATORGOD,
    "Wyrm": Race.WYRM,
    "Cyberse": Race.CYBERSE,
}
CLASSIFICATIONS = {
    "Normal": Classification.NORMAL,
    "Effect": Classification.EFFECT,
    "Pendulum": Classification.PENDULUM,
    "Tuner": Classification.TUNER,
    # specialsummon omitted
}
ABILITIES = {
    "Toon": Ability.TOON,
    "Spirit": Ability.SPIRIT,
    "Union": Ability.UNION,
    "Gemini": Ability.GEMINI,
    "Flip": Ability.FLIP,
}


MYSTERY_ATK_DEFS = {"?", "????", "X000"}


def normalize_video_game_title(title: str) -> str:
    """Removes what titles of a card's pages differ by, like its < and >."""
    return re.sub(r"[\s<>\uff1c\uff1e]", "", re.sub(r" \(card\)$", "", title)).lower()


def find_video_game_title(
    batcher: "YugipediaBatcher", title: str, suffix: str, category: str
) -> str:
    """Finds the title of a card's Master Duel or Duel Links page.
    They aren't always named exactly like the card's own page.
    """
    if category not in batcher.videoGameTitles:

        @batcher.getCategoryMembers(category)
        def onGetMembers(members: typing.List[int]):
            pass  # only used to fill categoryMembersCache, which also knows member titles

        batcher.videoGameTitles[category] = {
            normalize_video_game_title(x.name[: -len(suffix)]): x.name
            for x in batcher.categoryMembersCache.get(
                batcher.namesToIDs.get(category, category), []
            )
            if x.type == CategoryMemberType.PAGE and x.name.endswith(suffix)
        }
    return batcher.videoGameTitles[category].get(
        normalize_video_game_title(title), title + suffix
    )


def parse_md_alternate_arts(raw: str) -> typing.List[typing.Dict[str, typing.Any]]:
    """Parses a Master Duel page's table of alternate arts. Each row has the art's number,
    the periods it was available in, and optionally where it was available from.
    """
    arts: typing.List[typing.Dict[str, typing.Any]] = []
    for row in raw.split("\n"):
        cols = [x.strip() for x in row.split(";")]
        if not re.fullmatch(r"\d+", cols[0]):
            continue
        periods = []
        for raw_period in cols[1].split("*") if len(cols) > 1 else []:
            dates = [_parse_date(x.strip()) for x in raw_period.split(" - ")]
            if len(dates) == 2 and all(dates):
                periods.append(
                    {"startDate": dates[0].isoformat(), "endDate": dates[1].isoformat()}
                )
        source = _strip_markup(cols[2]).strip() if len(cols) > 2 else ""
        arts.append(
            {
                "number": int(cols[0]),
                **({"periods": periods} if periods else {}),
                **({"source": source} if source else {}),
            }
        )
    return arts


def _strip_markup(s: str) -> str:
    return "\n".join(
        wikitextparser.remove_markup(
            re.sub(
                r"\{\{[Rr]uby\|([^\|]*)\|(?:[^\}]*)?\}\}",
                r"\1",
                x.replace("<br />", "\n"),
            )
        )
        for x in s.split("\n")
    )


def is_alternate_card_page(card: Card, page: int, title: str) -> bool:
    """Is this not the card's main page, the one titled like the card?"""
    en_text = card.text.get(Language.ENGLISH)
    return bool(
        en_text
        and title != en_text.name
        and any(
            x.name == en_text.name and x.id != page for x in card.yugipedia_pages or []
        )
    )


def parse_card(
    batcher: "YugipediaBatcher",
    page: int,
    card: Card,
    data: wikitextparser.WikiText,
    categories: typing.List[int],
    banlists: typing.Dict[str, typing.List["Banlist"]],
    series_members: typing.Dict[str, typing.Set[Card]],
    genesys_banlist: typing.Dict[datetime.date, typing.Dict[str, float]],
    errata_titles: typing.Optional[typing.Set[str]] = None,
) -> bool:
    """
    Parse a card from a wiki page. Returns False if this is not actually a valid card
    for the database, and True otherwise.
    """

    title = batcher.idsToNames.get(page)
    if title is None:
        logging.warning(f"Card page has no title: {page}")
        return False

    # An alternate page, e.g. "Polymerization (alternate password)" or "Dark Magician
    # (Arkana)": it still leads to the card, but only the main page describes it
    if is_alternate_card_page(card, page, title):
        if not any(x.id == page for x in card.yugipedia_pages):
            card.yugipedia_pages.append(ExternalIdPair(title, page))
        return True

    for possibly_out_of_date_set in series_members.values():
        # we do this to ensure that we don't cache bad data when a series is removed from a card
        if card in possibly_out_of_date_set:
            possibly_out_of_date_set.remove(card)

    cardtable = next(
        iter([x for x in data.templates if x.name.strip().lower() == "cardtable2"])
    )

    rush_duel_flag = get_table_entry(cardtable, "rush_duel")
    if rush_duel_flag and rush_duel_flag.strip().lower() == "true":
        logging.debug(f"Skipping Rush Duel card: {title}")
        return False

    card.text = {}
    for locale, key in LOCALES.items():
        lang = Language.normalize(key)

        value = get_table_entry(cardtable, locale + "_name" if locale else "name")
        if not locale and title.startswith("Token ("):
            # All of these are officially named "Token"; keep them apart
            value = title
        elif not locale and not value:
            # "Duel Academy (card)" is named "Duel Academy"
            value = re.sub(r" \(card\)$", "", title)
        if value and value.strip():
            value = _strip_markup(value.strip())
            card.text[lang] = CardText(name=value)

        value = get_table_entry(
            cardtable,
            locale + "_lore" if locale else "lore",
            get_table_entry(cardtable, locale + "_text" if locale else "text"),
        )
        if value and value.strip():
            if lang not in card.text:
                # logging.warn(f"Card has no name in {key} but has effect: {title}")
                pass
            else:
                card.text[lang].effect = _strip_markup(value.strip())

        value = get_table_entry(
            cardtable, locale + "_pendulum_effect" if locale else "pendulum_effect"
        )
        if value and value.strip():
            if lang not in card.text:
                # logging.warn(f"Card has no name in {key} but has pend. effect: {title}")
                pass
            else:
                card.text[lang].pendulum_effect = _strip_markup(value.strip())

        if any(
            (
                t.name.strip() == "Unofficial name"
                or t.name.strip() == "Unofficial lore"
                or t.name.strip() == "Unofficial text"
            )
            and len(t.arguments) > 0
            and LOCALES_FULL.get(t.arguments[0].value.strip()) == key
            for t in data.templates
        ):
            if lang not in card.text:
                # logging.warn(f"Card has no name in {key} but is unofficial: {title}")
                pass
            else:
                card.text[lang].official = False

    if Language.ENGLISH not in card.text:
        card.text[Language.ENGLISH] = CardText(name=title, official=False)
    elif not card.text[Language.ENGLISH].name:
        card.text[Language.ENGLISH].name = title
        card.text[Language.ENGLISH].official = False

    if card.card_type in {
        CardType.MONSTER,
        CardType.TOKEN,
    }:  # parse monsterlike cards' common attributes
        typeline = get_table_entry(cardtable, "types")
        if not typeline:
            typeline = ""
            if card.card_type != CardType.TOKEN:
                logging.warn(f"Monster has no typeline: {title}")
                return False

        value = get_table_entry(cardtable, "attribute")
        if not value:
            # logging.warn(f"Monster has no attribute: {title}")
            pass  # some illegal-for-play monsters have no attribute
        else:
            value = value.strip().lower()
            if value == "???":
                pass  # attribute to be announced; omit it
            elif value not in Attribute._value2member_map_:
                if card.card_type != CardType.TOKEN:
                    logging.warn(f"Unknown attribute '{value.strip()}' in {title}")
            else:
                card.attribute = Attribute(value)

        typeline = [
            re.sub(r"<!--.*-->", r"", x).strip()
            for x in typeline.split("/")
            if x.strip()
        ]

        for x in typeline:
            if (
                x
                not in {
                    "",
                    "?",
                    "???",
                    "Token",
                    "Counter",
                }  # type to be announced or is token; omit it
                and x not in MONSTER_CARD_TYPES
                and x not in TYPES
                and x not in CLASSIFICATIONS
                and x not in ABILITIES
            ):
                logging.warn(f"Monster typeline bit unknown in {title}: {x}")

        if not card.monster_card_types:
            card.monster_card_types = []
        for k, v in MONSTER_CARD_TYPES.items():
            if k in typeline and v not in card.monster_card_types:
                card.monster_card_types.append(v)
        for k, v in TYPES.items():
            if k in typeline:
                card.type = v
        if not card.classifications:
            card.classifications = []
        for k, v in CLASSIFICATIONS.items():
            if k in typeline and v not in card.classifications:
                card.classifications.append(v)
        # YGOPRODeck calls Normal Pendulum Tuners "Pendulum Tuner Effect Monster"
        if (
            "Normal" in typeline
            and "Effect" not in typeline
            and Classification.EFFECT in card.classifications
        ):
            card.classifications.remove(Classification.EFFECT)
        if not card.abilities:
            card.abilities = []
        for k, v in ABILITIES.items():
            if k in typeline and v not in card.abilities:
                card.abilities.append(v)
        # if not card.type and "???" not in typeline:
        #     # some illegal-for-play monsters have no type
        #     logging.warn(f"Monster has no type: {title}")

        value = get_table_entry(cardtable, "level")
        if value and value.strip() != "???":
            try:
                card.level = int(value)
            except ValueError:
                if card.card_type != CardType.TOKEN:
                    logging.warn(f"Unknown level '{value.strip()}' in {title}")
                    return False

        value = get_table_entry(cardtable, "atk")
        if value and value.strip() != "???":
            try:
                card.atk = "?" if value.strip() in MYSTERY_ATK_DEFS else int(value)
            except ValueError:
                logging.warn(f"Unknown ATK '{value.strip()}' in {title}")
                if card.card_type != CardType.TOKEN:
                    return False
        value = get_table_entry(cardtable, "def")
        if value and value.strip() != "???":
            try:
                card.def_ = "?" if value.strip() in MYSTERY_ATK_DEFS else int(value)
            except ValueError:
                logging.warn(f"Unknown DEF '{value.strip()}' in {title}")
                if card.card_type != CardType.TOKEN:
                    return False

    if card.card_type == CardType.MONSTER:
        value = get_table_entry(cardtable, "rank")
        if value and value.strip() != "???":
            try:
                card.rank = int(value)
            except ValueError:
                logging.warn(f"Unknown rank '{value.strip()}' in {title}")
                return False

        value = get_table_entry(cardtable, "pendulum_scale")
        if value and value.strip() != "???":
            try:
                card.scale = int(value)
            except ValueError:
                logging.warn(f"Unknown scale '{value.strip()}' in {title}")
                return False

        value = get_table_entry(cardtable, "link_arrows")
        if value:
            card.link_arrows = []
            for x in value.split(","):
                arrow_str = x.lower().replace("-", "").strip()
                if arrow_str in LinkArrow._value2member_map_:
                    card.link_arrows.append(LinkArrow(arrow_str))
                elif arrow_str:
                    logging.warn(f"Unknown link arrow '{arrow_str}' in {title}")
    elif card.card_type == CardType.SPELL or card.card_type == CardType.TRAP:
        value = get_table_entry(cardtable, "property")
        if not value:
            logging.warn(f"Spell/trap has no subcategory: {title}")
            return False
        subcategory_str = value.lower().replace("-", "").strip()
        if subcategory_str not in SubCategory._value2member_map_:
            logging.warn(f"Unknown subcategory '{subcategory_str}' in {title}")
            return False
        card.subcategory = SubCategory(subcategory_str)
    elif card.card_type == CardType.TOKEN:
        pass
    elif card.card_type == CardType.SKILL:
        char = get_table_entry(cardtable, "character", "").strip()
        if char:
            card.character = char
        typeline = [
            x.strip()
            for x in get_table_entry(cardtable, "types", "").split("/")
            if x.strip()
        ]
        if len(typeline) == 3:
            card.skill_type = typeline[2]
        elif len(typeline) > 3:
            logging.warn(f"Found skill card {title} with weird typeline: {typeline}")
    else:
        logging.warn(f"Skipping {card.card_type} card: {title}")
        return False

    value = get_table_entry(cardtable, "password")
    if value:
        vmatch = re.match(r"^\d+", value.strip())
        if vmatch and value.strip() not in card.passwords:
            card.passwords.append(value.strip())
        if not vmatch and value.strip() and value.strip() != "none":
            logging.warn(f"Bad password '{value.strip()}' in card {title}")

    # generally, we want YGOProDeck to handle generic images
    # But if all else fails, we can add one!
    # Also re-check images for recent cards if they haven't been checked recently
    should_fetch_yugipedia_images = all(
        (not image.card_art and not image.crop_art)
        or "yugipedia.com" in (image.card_art or "")
        for image in card.images
    ) or (
        is_card_recent(card) and any(should_refresh_image(img) for img in card.images)
    )

    in_images_raw = get_table_entry(cardtable, "image")
    if in_images_raw:
        in_images = [
            [x.strip() for x in x.split(";")]
            for x in in_images_raw.split("\n")
            if x.strip()
        ]

        def add_image(
            in_image: list, out_image: CardImage, update_card_art: bool = True
        ):
            if len(in_image) == 1:
                card_file = in_image[0]
                artwork_file = None
            elif len(in_image) == 2:
                card_file = in_image[1]
                artwork_file = None
            elif len(in_image) == 3:
                card_file = in_image[1]
                artwork_file = in_image[2]
            else:
                logging.warn(f"Weird image string for {title}: {' ; '.join(in_image)}")
                return

            if update_card_art:

                @batcher.getImageURL("File:" + card_file)
                def onGetCardImage(url: str):
                    out_image.card_art = url
                    out_image.last_checked = datetime.datetime.now()

            # Supplement crop_art from Yugipedia when YGOProDeck hasn't provided it.
            if artwork_file and not out_image.crop_art:

                def _fill_crop(img: CardImage, fname: str) -> None:
                    @batcher.getImageURL("File:" + fname)
                    def onGetArtwork(url: str):
                        img.crop_art = url

                _fill_crop(out_image, artwork_file)

        for image in card.images:
            if len(in_images) == 0:
                logging.warning(
                    f'mismatch between number of images known and found in "{title}"\'s page!'
                )
            else:
                in_image = in_images.pop(0)
                # update_card_art only when needed; always check for missing crop_art.
                add_image(
                    in_image, image, update_card_art=should_fetch_yugipedia_images
                )
        # Always add artworks that Yugipedia lists beyond what we already have
        # (e.g. a new artwork registered on Yugipedia but not yet in YGOProDeck).
        for in_image in in_images:
            new_image = CardImage(id=uuid.uuid4())
            if len(card.passwords) == 1:
                # we don't have the full ability to correspond passwords here
                # but this will do for 99% of cards
                new_image.password = card.passwords[0]
            add_image(in_image, new_image, update_card_art=True)
            card.images.append(new_image)

    md_title = find_video_game_title(batcher, title, MD_DISAMBIG_SUFFIX, CAT_MD_CARDS)

    @batcher.getPageContents(md_title)
    def onGetMD(raw_vg_data: str):
        vg_data = wikitextparser.parse(raw_vg_data)
        for vg_table in [
            x for x in vg_data.templates if x.name.strip().lower() == "master duel card"
        ]:
            rarity = get_table_entry(vg_table, "rarity")
            if rarity and rarity.strip():
                rarity = rarity.strip().lower()
                if rarity in {"?", "???"}:
                    pass  # unknown rarity; this is fine
                elif rarity not in VideoGameRaity._value2member_map_:
                    logging.warn(
                        f"Found MD page for '{md_title}' with invalid rarity: {rarity}"
                    )
                else:
                    card.master_duel_rarity = VideoGameRaity(rarity)

            card.master_duel_alternate_arts = parse_md_alternate_arts(
                get_table_entry(vg_table, "alternate_art", "")
            )
            image_base = re.sub(r"\W", "", md_title[: -len(MD_DISAMBIG_SUFFIX)])
            for art in card.master_duel_alternate_arts:

                def add_art_image(art: typing.Dict[str, typing.Any]):
                    @batcher.getImageURL(
                        f"File:{image_base}-MADU-EN-VG-artwork-{art['number']}.png"
                    )
                    def onGetImage(url: str):
                        art["image"] = url

                add_art_image(art)

        card.master_duel_craftable = True

        @batcher.getPageID(CAT_MD_UNCRAFTABLE)
        def onGetCatID(uncraftable_id: int, _: str):
            @batcher.getPageCategories(md_title)
            def onGetCats(cats: typing.List[int]):
                if uncraftable_id in cats:
                    card.master_duel_craftable = False

    dl_title = find_video_game_title(batcher, title, DL_DISAMBIG_SUFFIX, CAT_DL_CARDS)

    @batcher.getPageContents(dl_title)
    def onGetDL(raw_vg_data: str):
        vg_data = wikitextparser.parse(raw_vg_data)
        for vg_table in [
            x for x in vg_data.templates if x.name.strip().lower() == "duel links card"
        ]:
            rarity = get_table_entry(vg_table, "rarity")
            if rarity and rarity.strip():
                rarity = rarity.strip().lower()
                if rarity in {"?", "???"}:
                    pass  # unknown rarity; this is fine
                elif rarity not in VideoGameRaity._value2member_map_:
                    logging.warn(
                        f"Found DL page for '{dl_title}' with invalid rarity: {rarity}"
                    )
                else:
                    card.duel_links_rarity = VideoGameRaity(rarity)

    limit_text = get_table_entry(cardtable, "limitation_text")
    if limit_text and limit_text.strip():
        card.illegal = True
        card.legality.clear()
    else:
        for rawformat, ban_history in banlists.items():
            if rawformat not in Format._value2member_map_:
                logging.warn(f"Found unknown legality format in {title}: {rawformat}")
                continue
            format = Format(rawformat)

            card_history = card.legality.get(format)
            if card_history:
                card_history.history.clear()

            for history_item in ban_history:
                if title in history_item.cards:
                    legality = history_item.cards[title]
                    if not card_history:
                        card.legality.setdefault(
                            format, CardLegality(legality=legality)
                        )
                        card_history = card.legality[format]
                    card_history.legality = legality
                    card_history.history.append(
                        LegalityPeriod(legality=legality, date=history_item.date)
                    )

        # Check if card appears in any genesys point list
        # Try matching by Yugipedia page title first, then by English card name
        card_in_genesys = any(title in info for info in genesys_banlist.values())
        genesys_lookup_name = title

        if not card_in_genesys:
            # Fallback: try the card's English name (may differ from page title)
            en_text = card.text.get(Language.ENGLISH)
            card_en_name = en_text.name if en_text else None
            if card_en_name and card_en_name != title:
                card_in_genesys = any(
                    card_en_name in info for info in genesys_banlist.values()
                )
                if card_in_genesys:
                    genesys_lookup_name = card_en_name
                    logging.info(
                        f"Genesys match by en_name fallback: "
                        f"'{card_en_name}' (page: '{title}')"
                    )

        # Create genesys data if card is in point list OR has valid TCG legality
        if card_in_genesys or any(
            f is Format.TCG
            and (
                h.legality is not Legality.UNKNOWN
                and h.legality is not Legality.UNRELEASED
            )
            for f, h in card.legality.items()
        ):
            genesys_info = CardLegality(points=0)
            last_points = 0
            for date, points in sorted(
                {
                    date: info[genesys_lookup_name]
                    for date, info in genesys_banlist.items()
                    if genesys_lookup_name in info
                }.items(),
                key=lambda kv: kv[0],
            ):
                if points != last_points:
                    genesys_info.history.append(
                        LegalityPeriod(points=points, date=date)
                    )
                last_points = points
            genesys_info.points = last_points
            card.legality[Format.GENESYS] = genesys_info
            if card_in_genesys and last_points > 0:
                logging.info(f"Genesys points assigned: '{title}' = {last_points} pts")

    for archseries in [
        x.strip()
        for x in get_table_entry(cardtable, "archseries", "")
        .replace("*", "")
        .split("\n")
        if x.strip()
    ]:
        series_members.setdefault(archseries.lower(), set())
        series_members[archseries.lower()].add(card)

    if not card.yugipedia_pages:
        card.yugipedia_pages = []
    for existing_page in card.yugipedia_pages or []:
        if not existing_page.name and existing_page.id == page:
            existing_page.name = title
        elif not existing_page.id and existing_page.name == title:
            existing_page.id = page
    if not any(x.id == page for x in card.yugipedia_pages):
        card.yugipedia_pages.append(ExternalIdPair(title, page))

    value = get_table_entry(cardtable, "database_id", "")
    vmatch = re.match(r"^\d+", value.strip())
    if vmatch:
        card.db_id = int(vmatch.group(0))

    if errata_titles is not None:
        errata_title = ERRATA_NAMESPACE + title
        if errata_title in errata_titles:

            @batcher.getPageContents(errata_title)
            def onGetErrata(raw_errata: str):
                card.errata = parse_errata(raw_errata)

        else:
            card.errata = {}

    return True


ERRATA_NAMESPACE = "Card Errata:"

ERRATA_SECTION_LANGS = {
    "english": Language.ENGLISH,
    "french": Language.FRENCH,
}
"""Errata sections we import, by heading. Only cards in these categories get their errata page fetched."""
ERRATA_CATS = [
    "Category:Cards with English errata",
    "Category:Cards with French errata",
]

ERRATA_PENDULUM_LABELS = {"pendulum effect", "pendulum effects", "effet pendule"}
ERRATA_MONSTER_LABELS = {
    "monster effect",
    "card text",
    "flavor text",
    "effet de monstre",
    "texte de carte",
    "texte d'ambiance",
}

_ERRATA_DIFF_TAGS = {
    "<ins>": "",
    "</ins>": "",
    "<del>": "",
    "</del>": "",
}
_ERRATA_DIFF_TAG_RE = re.compile(r"<\s*(/?)\s*(ins|del)\s*>", re.IGNORECASE)
_ERRATA_SET_CODE_RE = re.compile(r"^[0-9A-Z!]+-[0-9A-Z]+$")
_ERRATA_DATE_RE = re.compile(
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s*\d{4}"
)
# Errata references come from wiki-editable text and end up as links in apps,
# so only official sources and web archives are kept (a vandal could add a phishing link)
_ERRATA_REFERENCE_DOMAINS = (
    "yugioh-card.com",
    "konami.com",
    "viz.com",
    "web.archive.org",
    "archive.is",
    "archive.ph",
    "archive.today",
    "archive.vn",
)


def _is_trusted_errata_reference(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and any(
        host == domain or host.endswith("." + domain)
        for domain in _ERRATA_REFERENCE_DOMAINS
    )


def get_errata_pages(batcher: "YugipediaBatcher") -> typing.Set[str]:
    """Titles of all errata pages (``Card Errata:...``) with errata in a language we import."""
    result: typing.Set[str] = set()
    for cat in ERRATA_CATS:

        @batcher.getCategoryMembers(cat)
        def onGetMembers(members: typing.List[int]):
            pass  # only used to fill categoryMembersCache, which also knows member titles

        result.update(
            x.name
            for x in batcher.categoryMembersCache.get(batcher.namesToIDs.get(cat), [])
            if x.type == CategoryMemberType.PAGE
        )

    return result


def _parse_errata_text(
    raw: str,
) -> typing.Tuple[typing.Optional[str], typing.Optional[str]]:
    """Returns (plain text, text keeping <ins>/<del> tags). The latter is None when it has no such tags."""
    s = re.sub(r"<\s*br\s*/?\s*>", "\n", raw.strip(), flags=re.IGNORECASE)
    s = _ERRATA_DIFF_TAG_RE.sub(
        lambda m: _ERRATA_DIFF_TAGS[f"<{m.group(1)}{m.group(2).lower()}>"], s
    )
    s = re.sub(r"<[^>]*>", "", s)  # any other HTML (<span>, <sup>...)
    s = _strip_markup(s)
    s = "\n".join(line.strip() for line in s.split("\n")).strip()
    if not s:
        return None, None

    plain = s
    diff = s
    for tag, placeholder in _ERRATA_DIFF_TAGS.items():
        plain = plain.replace(placeholder, "")
        diff = diff.replace(placeholder, tag)
    plain = re.sub(r"[ \t]{2,}", " ", plain).strip()
    return plain, (diff if diff != plain else None)


def _split_errata_lore(raw: str) -> typing.Tuple[typing.Optional[str], str]:
    """Splits a pendulum lore into (pendulum effect, monster effect), removing their labels."""
    parts = re.split(r"<hr\s*/?>", raw, flags=re.IGNORECASE)
    if len(parts) != 2:
        return None, raw

    def unlabel(part: str) -> typing.Tuple[typing.Optional[str], str]:
        m = re.match(r"\s*'''([^']+?)'''\s*:?\s*", part)
        if m:
            label = m.group(1).strip().rstrip(":").strip().lower()
            if label in ERRATA_PENDULUM_LABELS or label in ERRATA_MONSTER_LABELS:
                return label, part[m.end() :]
        return None, part

    label0, part0 = unlabel(parts[0])
    label1, part1 = unlabel(parts[1])
    if label0 in ERRATA_MONSTER_LABELS and label1 in ERRATA_PENDULUM_LABELS:
        return part1, part0
    if label0 in ERRATA_PENDULUM_LABELS or label1 in ERRATA_MONSTER_LABELS:
        return part0, part1
    # not a pendulum card; some old pages put the ATK/DEF line below a <hr />
    return None, parts[0]


def _parse_errata_caption(raw: str, version: CardErrataVersion, lang: Language):
    parsed = wikitextparser.parse(raw)
    for link in parsed.wikilinks:
        target = link.target.strip()
        if _ERRATA_SET_CODE_RE.match(target):
            version.printings.append(target)
        elif target:
            version.set_names.append(target)
    for template in parsed.templates:
        if template.name.strip().lower() == "database link" and template.arguments:
            cid = template.arguments[0].value.strip()
            if cid.isascii() and cid.isdigit():
                version.reference = f"https://www.db.yugioh-card.com/yugiohdb/card_search.action?ope=2&cid={cid}&request_locale={lang.value}"
            else:
                logging.warning(f"Ignoring errata Database link with bad cid: {cid!r}")
    if not version.reference:
        for link in parsed.external_links:
            if _is_trusted_errata_reference(link.url):
                version.reference = link.url.strip()
                break
            logging.warning(f"Ignoring untrusted errata reference: {link.url!r}")
    # an explicit date (e.g. "Official Card Reference (November 23, 2008)") beats the release date of a set
    # (dates inside <ref>s are those of articles/accesses, not of the text)
    found_date = _ERRATA_DATE_RE.search(
        re.sub(r"<ref[^>]*?(?:/>|>.*?</ref>)", "", raw, flags=re.DOTALL)
    )
    if found_date:
        version.date = _parse_date(found_date.group(0))
        version.date_source = ERRATA_DATE_SOURCE_EXPLICIT


def parse_errata(
    raw_data: str,
) -> typing.Dict[Language, typing.List[CardErrataVersion]]:
    """Parses a ``Card Errata:`` page. Returns the text versions found per language, original first."""
    result: typing.Dict[Language, typing.List[CardErrataVersion]] = {}

    for section in wikitextparser.parse(raw_data).sections:
        lang = ERRATA_SECTION_LANGS.get((section.title or "").strip().lower())
        if lang is None:
            continue

        for table in wikitextparser.parse(section.contents).templates:
            if table.name.strip().lower() != "errata table":
                continue

            args = {
                arg.name.strip(): arg.value
                for arg in table.arguments
                if arg.value.strip()
            }
            indices = sorted(
                {
                    int(m.group(2))
                    for m in (
                        re.match(r"^(name|lore|card_type|cap|image)(\d+)$", k)
                        for k in args
                    )
                    if m
                }
            )

            versions: typing.List[CardErrataVersion] = []
            for i in indices:
                version = CardErrataVersion()
                prev = versions[-1] if versions else None

                if f"name{i}" in args:
                    version.name, version.name_diff = _parse_errata_text(
                        args[f"name{i}"]
                    )
                elif prev:
                    version.name = prev.name

                if f"lore{i}" in args:
                    pendulum, lore = _split_errata_lore(args[f"lore{i}"])
                    version.effect, version.effect_diff = _parse_errata_text(lore)
                    if pendulum is not None:
                        (
                            version.pendulum_effect,
                            version.pendulum_effect_diff,
                        ) = _parse_errata_text(pendulum)
                elif prev:
                    version.effect = prev.effect
                    version.pendulum_effect = prev.pendulum_effect

                if f"card_type{i}" in args:
                    version.type_line, version.type_line_diff = _parse_errata_text(
                        args[f"card_type{i}"]
                    )
                elif prev:
                    version.type_line = prev.type_line

                if f"cap{i}" in args:
                    _parse_errata_caption(args[f"cap{i}"], version, lang)

                versions.append(version)

            if len(versions) >= 2:
                result.setdefault(lang, []).extend(versions)

    return result


CARD_GALLERY_NAMESPACE = "Set Card Galleries:"

#   | c     | common                         = {{ safesubst:<noinclude/>#if: {{{full|}}} | Common                                  | C     }}
#   | nr    | normal                         = {{ safesubst:<noinclude/>#if: {{{full|}}} | Normal Rare                             | NR    }}
#   | sp    | short print                    = {{ safesubst:<noinclude/>#if: {{{full|}}} | Short Print                             | SP    }}
#   | ssp   | super short print              = {{ safesubst:<noinclude/>#if: {{{full|}}} | Super Short Print                       | SSP   }}
#   | hfr   | holofoil                       = {{ safesubst:<noinclude/>#if: {{{full|}}} | Holofoil Rare                           | HFR   }}
#   | r     | rare                           = {{ safesubst:<noinclude/>#if: {{{full|}}} | Rare                                    | R     }}
#   | sr    | super                          = {{ safesubst:<noinclude/>#if: {{{full|}}} | Super Rare                              | SR    }}
#   | ur    | ultra                          = {{ safesubst:<noinclude/>#if: {{{full|}}} | Ultra Rare                              | UR    }}
#   | utr   | ultimate                       = {{ safesubst:<noinclude/>#if: {{{full|}}} | Ultimate Rare                           | UtR   }}
#   | gr    | ghost                          = {{ safesubst:<noinclude/>#if: {{{full|}}} | Ghost Rare                              | GR    }}
#   | hr | hgr | holographic                 = {{ safesubst:<noinclude/>#if: {{{full|}}} | Holographic Rare                        | HGR   }}
#   | se | scr | secret                      = {{ safesubst:<noinclude/>#if: {{{full|}}} | Secret Rare                             | ScR   }}
#   | pscr  | prismatic secret               = {{ safesubst:<noinclude/>#if: {{{full|}}} | Prismatic Secret Rare                   | PScR  }}
#   | uscr  | ultra secret                   = {{ safesubst:<noinclude/>#if: {{{full|}}} | Ultra Secret Rare                       | UScR  }}
#   | scur  | secret ultra                   = {{ safesubst:<noinclude/>#if: {{{full|}}} | Secret Ultra Rare                       | ScUR  }}
#   | escr  | extra secret                   = {{ safesubst:<noinclude/>#if: {{{full|}}} | Extra Secret Rare                       | EScR  }}
#   | 20scr | 20th secret                    = {{ safesubst:<noinclude/>#if: {{{full|}}} | 20th Secret Rare                        | 20ScR }}
#   | qcscr | quarter century secret         = {{ safesubst:<noinclude/>#if: {{{full|}}} | Quarter Century Secret Rare             | QCScR }}
#   | 10000scr | 10000 secret                = {{ safesubst:<noinclude/>#if: {{{full|}}} | 10000 Secret Rare                       | 10000ScR }}
#   | altr  | str | alternate | starlight    = {{ safesubst:<noinclude/>#if: {{{full|}}} | Starlight Rare                          | StR   }}
#   | plr   | platinum                       = {{ safesubst:<noinclude/>#if: {{{full|}}} | Platinum Rare                           | PlR   }}
#   | plscr | platinum secret                = {{ safesubst:<noinclude/>#if: {{{full|}}} | Platinum Secret Rare                    | PlScR }}
#   | pr    | parallel                       = {{ safesubst:<noinclude/>#if: {{{full|}}} | Parallel Rare                           | PR    }}
#   | pc    | parallel common                = {{ safesubst:<noinclude/>#if: {{{full|}}} | Parallel Common                         | PC    }}
#   | npr   | normal parallel                = {{ safesubst:<noinclude/>#if: {{{full|}}} | Normal Parallel Rare                    | NPR   }}
#   | rpr   | rare parallel                  = {{ safesubst:<noinclude/>#if: {{{full|}}} | Rare Parallel Rare                      | RPR   }}
#   | spr   | super parallel                 = {{ safesubst:<noinclude/>#if: {{{full|}}} | Super Parallel Rare                     | SPR   }}
#   | upr   | ultra parallel                 = {{ safesubst:<noinclude/>#if: {{{full|}}} | Ultra Parallel Rare                     | UPR   }}
#   | scpr  | secret parallel                = {{ safesubst:<noinclude/>#if: {{{full|}}} | Secret Parallel Rare                    | ScPR  }}
#   | escpr | extra secret parallel          = {{ safesubst:<noinclude/>#if: {{{full|}}} | Extra Secret Parallel Rare              | EScPR }}
#   | h     | hobby                          = {{ safesubst:<noinclude/>#if: {{{full|}}} | Hobby Rare                              | H     }}
#   | sfr   | starfoil                       = {{ safesubst:<noinclude/>#if: {{{full|}}} | Starfoil Rare                           | SFR   }}
#   | msr   | mosaic                         = {{ safesubst:<noinclude/>#if: {{{full|}}} | Mosaic Rare                             | MSR   }}
#   | shr   | shatterfoil                    = {{ safesubst:<noinclude/>#if: {{{full|}}} | Shatterfoil Rare                        | SHR   }}
#   | cr    | collectors                     = {{ safesubst:<noinclude/>#if: {{{full|}}} | Collector's Rare                        | CR    }}
#   | hgpr  | holographic parallel           = {{ safesubst:<noinclude/>#if: {{{full|}}} | Holographic Parallel Rare               | HGPR  }}
#   | urpr  | ultra pharaohs | pharaohs      = {{ safesubst:<noinclude/>#if: {{{full|}}} | Ultra Rare (Pharaoh's Rare)             | URPR  }}
#   | kcc | kcn | kaiba corporation common | kaiba corporation normal = {{ safesubst:<noinclude/>#if: {{{full|}}} | Kaiba Corporation Common | KCC }}
#   | kcr   | kaiba corporation              = {{ safesubst:<noinclude/>#if: {{{full|}}} | Kaiba Corporation Rare                  | KCR   }}
#   | kcsr  | kaiba corporation super        = {{ safesubst:<noinclude/>#if: {{{full|}}} | Kaiba Corporation Super Rare            | KCSR  }}
#   | kcur  | kaiba corporation ultra        = {{ safesubst:<noinclude/>#if: {{{full|}}} | Kaiba Corporation Ultra Rare            | KCUR  }}
#   | kcscr | kaiba corporation secret       = {{ safesubst:<noinclude/>#if: {{{full|}}} | Kaiba Corporation Secret Rare           | KCScR }}
#   | mr | mlr | millennium                  = {{ safesubst:<noinclude/>#if: {{{full|}}} | Millennium Rare                         | MLR   }}
#   | mlsr  | millennium super               = {{ safesubst:<noinclude/>#if: {{{full|}}} | Millennium Super Rare                   | MLSR  }}
#   | mlur  | millennium ultra               = {{ safesubst:<noinclude/>#if: {{{full|}}} | Millennium Ultra Rare                   | MLUR  }}
#   | mlscr | millennium secret              = {{ safesubst:<noinclude/>#if: {{{full|}}} | Millennium Secret Rare                  | MLScR }}
#   | mlgr  | millennium gold                = {{ safesubst:<noinclude/>#if: {{{full|}}} | Millennium Gold Rare                    | MLGR  }}
#   | gur   | gold                           = {{ safesubst:<noinclude/>#if: {{{full|}}} | Gold Rare                               | GUR   }}
#   | gscr  | gold secret                    = {{ safesubst:<noinclude/>#if: {{{full|}}} | Gold Secret Rare                        | GScR  }}
#   | ggr   | ghost/gold                     = {{ safesubst:<noinclude/>#if: {{{full|}}} | Ghost/Gold Rare                         | GGR   }}
#   | pgr   | premium gold                   = {{ safesubst:<noinclude/>#if: {{{full|}}} | Premium Gold Rare                       | PGR   }}
#   | dpc   | duel terminal parallel common  = {{ safesubst:<noinclude/>#if: {{{full|}}} | Duel Terminal Parallel Common           | DPC   }}
#   | dnrpr                                  = {{ safesubst:<noinclude/>#if: {{{full|}}} | Duel Terminal Normal Rare Parallel Rare | DNRPR }}
#   | dnpr                                   = {{ safesubst:<noinclude/>#if: {{{full|}}} | Duel Terminal Normal Parallel Rare      | DNPR  }}
#   | drpr  | duel terminal  parallel        = {{ safesubst:<noinclude/>#if: {{{full|}}} | Duel Terminal Rare Parallel Rare        | DRPR  }}
#   | dspr  | duel terminal super parallel   = {{ safesubst:<noinclude/>#if: {{{full|}}} | Duel Terminal Super Parallel Rare       | DSPR  }}
#   | dupr  | duel terminal ultra parallel   = {{ safesubst:<noinclude/>#if: {{{full|}}} | Duel Terminal Ultra Parallel Rare       | DUPR  }}
#   | dscpr | duel terminal secret parallel  = {{ safesubst:<noinclude/>#if: {{{full|}}} | Duel Terminal Secret Parallel Rare      | DScPR }}
#   | rr    | rush                           = {{ safesubst:<noinclude/>#if: {{{full|}}} | Rush Rare                               | RR    }}
#   | grr   | gold rush                      = {{ safesubst:<noinclude/>#if: {{{full|}}} | Gold Rush Rare                          | GRR   }}
#   | orr   | over rush                      = {{ safesubst:<noinclude/>#if: {{{full|}}} | Over Rush Rare                          | ORR   }}

RARITY_STR_TO_ENUM = {
    "c": CardRarity.COMMON,
    "sp": CardRarity.SHORTPRINT,
    "ssp": CardRarity.SHORTPRINT,
    "nr": CardRarity.SHORTPRINT,
    "r": CardRarity.RARE,
    "sr": CardRarity.SUPER,
    "ur": CardRarity.ULTRA,
    "rar": CardRarity.ULTRA,  # not official, but typos were made in a few galleries (?)
    "urpurple": CardRarity.ULTRA_PURPLE,  # AFAIK, Yugipedia doesn't actually use this abbreviation; we use this for consistency's sake
    "urblue": CardRarity.ULTRA_BLUE,
    "urred": CardRarity.ULTRA_RED,
    "utr": CardRarity.ULTIMATE,
    "se": CardRarity.SECRET,
    "scr": CardRarity.SECRET,
    "scrred": CardRarity.SECRET_RED,
    "scrblue": CardRarity.SECRET_BLUE,
    "scr-blue": CardRarity.SECRET_BLUE,  # a typo made in a few set lists
    "uscr": CardRarity.ULTRASECRET,
    "pscr": CardRarity.PRISMATICSECRET,
    "hr": CardRarity.GHOST,
    "hgr": CardRarity.GHOST,
    "gr": CardRarity.GHOST,
    "pr": CardRarity.PARALLEL,
    "npr": CardRarity.COMMONPARALLEL,
    "pc": CardRarity.COMMONPARALLEL,
    "rpr": CardRarity.RAREPARALLEL,
    "spr": CardRarity.SUPERPARALLEL,
    "upr": CardRarity.ULTRAPARALLEL,
    "dpc": CardRarity.DTPC,
    "dnpr": CardRarity.DTPC,
    "dnrpr": CardRarity.DTPSP,
    "drpr": CardRarity.DTRPR,
    "dspr": CardRarity.DTSPR,
    "dupr": CardRarity.DTUPR,
    "dscpr": CardRarity.DTSCPR,
    "gur": CardRarity.GOLD,
    "10000scr": CardRarity.TENTHOUSANDSECRET,
    "20scr": CardRarity.TWENTITHSECRET,
    "cr": CardRarity.COLLECTORS,
    "escr": CardRarity.EXTRASECRET,
    "escpr": CardRarity.EXTRASECRETPARALLEL,
    "ggr": CardRarity.GOLDGHOST,
    "gscr": CardRarity.GOLDSECRET,
    "sfr": CardRarity.STARFOIL,
    "msr": CardRarity.MOSAIC,
    "shr": CardRarity.SHATTERFOIL,
    "hgpr": CardRarity.GHOSTPARALLEL,
    "plr": CardRarity.PLATINUM,
    "plscr": CardRarity.PLATINUMSECRET,
    "pgr": CardRarity.PREMIUMGOLD,
    "qcscr": CardRarity.TWENTYFIFTHSECRET,
    "scpr": CardRarity.SECRETPARALLEL,
    "altr": CardRarity.STARLIGHT,
    "str": CardRarity.STARLIGHT,
    "urpr": CardRarity.PHARAOHS,
    "kcc": CardRarity.KCCOMMON,
    "kcn": CardRarity.KCCOMMON,
    "kcr": CardRarity.KCRARE,
    "kcsr": CardRarity.KCSUPER,
    "kcur": CardRarity.KCULTRA,
    "kcscr": CardRarity.KCSECRET,
    "mr": CardRarity.MILLENIUM,
    "mlr": CardRarity.MILLENIUM,
    "mlsr": CardRarity.MILLENIUMSUPER,
    "mlur": CardRarity.MILLENIUMULTRA,
    "mlscr": CardRarity.MILLENIUMSECRET,
    "mlgr": CardRarity.MILLENIUMGOLD,
    "gmr": CardRarity.GRANDMASTER,
}

_RARITY_FTS_RAW: typing.List[typing.Tuple[typing.List[str], str]] = [
    (
        [
            "c",
            "common",
            "Common",
        ],
        "C",
    ),
    (
        [
            "nr",
            "normal",
            "Normal Rare",
        ],
        "NR",
    ),
    (
        [
            "sp",
            "short print",
            "Short Print",
        ],
        "SP",
    ),
    (
        [
            "ssp",
            "super short print",
            "Super Short Print",
        ],
        "SSP",
    ),
    (
        [
            "hfr",
            "holofoil",
            "Holofoil Rare",
        ],
        "HFR",
    ),
    (
        [
            "r",
            "rare",
            "Rare",
        ],
        "R",
    ),
    (
        [
            "sr",
            "super",
            "Super Rare",
        ],
        "SR",
    ),
    (
        [
            "ur",
            "ultra",
            "Ultra Rare",
        ],
        "UR",
    ),
    (
        [
            "urpurple",
            "Ultra Rare (Special Purple Version)",
        ],
        "URPurple",
    ),
    (
        [
            "urblue",
            "Ultra Rare (Special Blue Version)",
        ],
        "URBlue",
    ),
    (
        [
            "urred",
            "Ultra Rare (Special Red Version)",
        ],
        "URRed",
    ),
    (
        [
            "utr",
            "ultimate",
            "Ultimate Rare",
        ],
        "UtR",
    ),
    (
        [
            "gr",
            "ghost",
            "Ghost Rare",
        ],
        "GR",
    ),
    (
        [
            "hr",
            "hgr",
            "holographic",
            "Holographic Rare",
        ],
        "HGR",
    ),
    (
        [
            "se",
            "scr",
            "secret",
            "Secret Rare",
        ],
        "ScR",
    ),
    (
        [
            "pscr",
            "prismatic secret",
            "Prismatic Secret Rare",
        ],
        "PScR",
    ),
    (
        [
            "uscr",
            "ultra secret",
            "Ultra Secret Rare",
        ],
        "UScR",
    ),
    (
        [
            "scur",
            "secret ultra",
            "Secret Ultra Rare",
        ],
        "ScUR",
    ),
    (
        [
            "escr",
            "extra secret",
            "Extra Secret Rare",
        ],
        "EScR",
    ),
    (
        [
            "20scr",
            "20th secret",
            "20th Secret Rare",
        ],
        "20ScR",
    ),
    (
        [
            "qcscr",
            "quarter century secret",
            "Quarter Century Secret Rare",
        ],
        "QCScR",
    ),
    (
        [
            "10000scr",
            "10000 secret",
            "10000 Secret Rare",
        ],
        "10000ScR",
    ),
    (
        [
            "str",
            "starlight",
            "Starlight Rare",
            "alt",
            "altr",
            "alternate",
            "Alternate Rare",
        ],
        "StR",
    ),
    (
        [
            "plr",
            "platinum",
            "Platinum Rare",
        ],
        "PlR",
    ),
    (
        [
            "plscr",
            "platinum secret",
            "Platinum Secret Rare",
        ],
        "PlScR",
    ),
    (
        [
            "pr",
            "parallel",
            "Parallel Rare",
        ],
        "PR",
    ),
    (
        [
            "pc",
            "parallel common",
            "Parallel Common",
        ],
        "PC",
    ),
    (
        [
            "npr",
            "normal parallel",
            "Normal Parallel Rare",
        ],
        "NPR",
    ),
    (
        [
            "rpr",
            "rare parallel",
            "Rare Parallel Rare",
        ],
        "RPR",
    ),
    (
        [
            "spr",
            "super parallel",
            "Super Parallel Rare",
        ],
        "SPR",
    ),
    (
        [
            "upr",
            "ultra parallel",
            "Ultra Parallel Rare",
        ],
        "UPR",
    ),
    (
        [
            "scpr",
            "secret parallel",
            "Secret Parallel Rare",
        ],
        "ScPR",
    ),
    (
        [
            "escpr",
            "extra secret parallel",
            "Extra Secret Parallel Rare",
        ],
        "EScPR",
    ),
    (
        [
            "h",
            "hobby",
            "Hobby Rare",
        ],
        "H",
    ),
    (
        [
            "sfr",
            "starfoil",
            "Starfoil Rare",
        ],
        "SFR",
    ),
    (
        [
            "msr",
            "mosaic",
            "Mosaic Rare",
        ],
        "MSR",
    ),
    (
        [
            "shr",
            "shatterfoil",
            "Shatterfoil Rare",
        ],
        "SHR",
    ),
    (
        [
            "cr",
            "collectors",
            "Collectors Rare",
            "Collector's Rare",
        ],
        "CR",
    ),
    (
        [
            "hgpr",
            "holographic parallel",
            "Holographic Parallel Rare",
        ],
        "HGPR",
    ),
    (
        [
            "urpr",
            "ultra pharaohs",
            "pharaohs",
            "Ultra Rare (Pharaoh's Rare)",
        ],
        "URPR",
    ),
    (
        [
            "kcc",
            "kcn",
            "kaiba corporation common",
            "kaiba corporation normal",
            "Kaiba Corporation Common",
        ],
        "KCC",
    ),
    (
        [
            "kcr",
            "kaiba corporation",
            "Kaiba Corporation Rare",
        ],
        "KCR",
    ),
    (
        [
            "kcsr",
            "kaiba corporation super",
            "Kaiba Corporation Super Rare",
        ],
        "KCSR",
    ),
    (
        [
            "kcur",
            "kaiba corporation ultra",
            "Kaiba Corporation Ultra Rare",
        ],
        "KCUR",
    ),
    (
        [
            "kcscr",
            "kaiba corporation secret",
            "Kaiba Corporation Secret Rare",
        ],
        "KCScR",
    ),
    (
        [
            "mr",
            "mlr",
            "millennium",
            "Millennium Rare",
        ],
        "MLR",
    ),
    (
        [
            "mlsr",
            "millennium super",
            "Millennium Super Rare",
        ],
        "MLSR",
    ),
    (
        [
            "mlur",
            "millennium ultra",
            "Millennium Ultra Rare",
        ],
        "MLUR",
    ),
    (
        [
            "mlscr",
            "millennium secret",
            "Millennium Secret Rare",
        ],
        "MLScR",
    ),
    (
        [
            "mlgr",
            "millennium gold",
            "Millennium Gold Rare",
        ],
        "MLGR",
    ),
    (
        [
            "gur",
            "gold",
            "Gold Rare",
        ],
        "GUR",
    ),
    (
        [
            "gscr",
            "gold secret",
            "Gold Secret Rare",
        ],
        "GScR",
    ),
    (
        [
            "ggr",
            "ghost/gold",
            "Ghost/Gold Rare",
        ],
        "GGR",
    ),
    (
        [
            "pgr",
            "premium gold",
            "Premium Gold Rare",
        ],
        "PGR",
    ),
    (
        [
            "dpc",
            "duel terminal parallel common",
            "Duel Terminal Parallel Common",
        ],
        "DPC",
    ),
    (
        [
            "dnrpr",
            "Duel Terminal Normal Rare Parallel Rare",
        ],
        "DNRPR",
    ),
    (
        [
            "dnpr",
            "Duel Terminal Normal Parallel Rare",
        ],
        "DNPR",
    ),
    (
        [
            "drpr",
            "duel terminal parallel",
            "Duel Terminal Rare Parallel Rare",
        ],
        "DRPR",
    ),
    (
        [
            "dspr",
            "duel terminal super parallel",
            "Duel Terminal Super Parallel Rare",
        ],
        "DSPR",
    ),
    (
        [
            "dupr",
            "duel terminal ultra parallel",
            "Duel Terminal Ultra Parallel Rare",
        ],
        "DUPR",
    ),
    (
        [
            "dscpr",
            "duel terminal secret parallel",
            "Duel Terminal Secret Parallel Rare",
        ],
        "DScPR",
    ),
    (
        [
            "rr",
            "rush",
            "Rush Rare",
        ],
        "RR",
    ),
    (
        [
            "grr",
            "gold rush",
            "Gold Rush Rare",
        ],
        "GRR",
    ),
    (
        [
            "scrred",
            "Secret Rare (Special Red Version)",
        ],
        "ScRRed",
    ),
    (
        [
            "scrblue",
            "Secret Rare (Special Blue Version)",
        ],
        "ScRBlue",
    ),
    (["orr", "over rush", "Over Rush Rare"], "ORR"),
    (
        [
            "gmr",
            "grand master",
            "Grand Master Rare",
        ],
        "GMR",
    ),
]
RAIRTY_FULL_TO_SHORT = {kk.lower(): v for k, v in _RARITY_FTS_RAW for kk in k}

FULL_RARITY_STR_TO_ENUM = {
    "common": CardRarity.COMMON,  # c
    "short print": CardRarity.SHORTPRINT,  # sp
    "super short print": CardRarity.SHORTPRINT,  # ssp
    "normal rare": CardRarity.SHORTPRINT,  # nr
    "rare": CardRarity.RARE,  # r
    "super rare": CardRarity.SUPER,  # sr
    "ultra rare": CardRarity.ULTRA,  # ur
    "ultra rare (special purple version)": CardRarity.ULTRA_PURPLE,
    "ultra rare (special blue version)": CardRarity.ULTRA_BLUE,
    "ultra rare (special red version)": CardRarity.ULTRA_RED,
    "ultimate rare": CardRarity.ULTIMATE,  # utr
    "secret rare": CardRarity.SECRET,  # se / scr
    "secret rare (special red version)": CardRarity.SECRET_RED,
    "secret rare (special blue version)": CardRarity.SECRET_BLUE,
    "secret rare special blue version": CardRarity.SECRET_BLUE,  # a typo made in a few set lists
    "ultra secret rare": CardRarity.ULTRASECRET,  # uscr
    "prismatic secret rare": CardRarity.PRISMATICSECRET,  # pscr
    "holographic rare": CardRarity.GHOST,  # hr / hgr
    "ghost rare": CardRarity.GHOST,  # gr
    "parallel rare": CardRarity.PARALLEL,  # pr
    "normal parallel rare": CardRarity.COMMONPARALLEL,  # npr
    "parallel common": CardRarity.COMMONPARALLEL,  # pc
    "rare parallel rare": CardRarity.RAREPARALLEL,  # rpr
    "super parallel rare": CardRarity.SUPERPARALLEL,  # spr
    "ultra parallel rare": CardRarity.ULTRAPARALLEL,  # upr
    "duel terminal parallel common": CardRarity.DTPC,  # dpc
    "duel terminal normal parallel rare": CardRarity.DTPC,  # dnpr
    "duel terminal rare parallel rare": CardRarity.DTPSP,  # drpr
    "duel terminal normal rare parallel rare": CardRarity.DTRPR,  # dnrpr
    "duel terminal super parallel rare": CardRarity.DTSPR,  # dspr
    "duel terminal ultra parallel rare": CardRarity.DTUPR,  # dupr
    "duel terminal secret parallel rare": CardRarity.DTSCPR,  # dscpr
    "gold rare": CardRarity.GOLD,  # gur
    "10000 secret rare": CardRarity.TENTHOUSANDSECRET,  # 10000scr
    "20th secret rare": CardRarity.TWENTITHSECRET,  # 20scr
    "collector's rare": CardRarity.COLLECTORS,  # cr
    "collectors rare": CardRarity.COLLECTORS,  # cr
    "extra secret": CardRarity.EXTRASECRET,  # escr
    "extra secret rare": CardRarity.EXTRASECRET,  # escr
    "extra secret parallel rare": CardRarity.EXTRASECRETPARALLEL,  # escpr
    "ghost/gold rare": CardRarity.GOLDGHOST,  # ggr
    "gold secret rare": CardRarity.GOLDSECRET,  # gscr
    "starfoil rare": CardRarity.STARFOIL,  # sfr
    "starfoil": CardRarity.STARFOIL,  # sfr
    "mosaic rare": CardRarity.MOSAIC,  # msr
    "shatterfoil rare": CardRarity.SHATTERFOIL,  # shr
    "holographic parallel rare": CardRarity.GHOSTPARALLEL,  # hgpr
    "platinum rare": CardRarity.PLATINUM,  # plr
    "platinum secret rare": CardRarity.PLATINUMSECRET,  # plscr
    "premium gold rare": CardRarity.PREMIUMGOLD,  # pgr
    "quarter century secret rare": CardRarity.TWENTYFIFTHSECRET,  # qcscr
    "secret parallel rare": CardRarity.SECRETPARALLEL,  # scpr
    "starlight rare": CardRarity.STARLIGHT,  # altr / str
    "alternate rare": CardRarity.STARLIGHT,  # altr / str
    "ultra rare (pharaoh's rare)": CardRarity.PHARAOHS,  # urpr
    "kaiba corporation common": CardRarity.KCCOMMON,  # kcc / kcn
    "kaiba corporation rare": CardRarity.KCRARE,  # kcr
    "kaiba corporation super rare": CardRarity.KCSUPER,  # kcsr
    "kaiba corporation ultra rare": CardRarity.KCULTRA,  # kcur
    "kaiba corporation secret rare": CardRarity.KCSECRET,  # kcscr
    "millennium rare": CardRarity.MILLENIUM,  # mr / mlr
    "millennium super rare": CardRarity.MILLENIUMSUPER,  # mlsr
    "millennium ultra rare": CardRarity.MILLENIUMULTRA,  # mlur
    "millennium secret rare": CardRarity.MILLENIUMSECRET,  # mlscr
    "millennium gold rare": CardRarity.MILLENIUMGOLD,  # mlgr
    "grand master rare": CardRarity.GRANDMASTER,  # gmr
}

EDITION_STR_TO_ENUM = {
    "1E": SetEdition.FIRST,
    "UE": SetEdition.UNLIMTED,
    "REPRINT": SetEdition.UNLIMTED,
    "LE": SetEdition.LIMITED,
    "DT": SetEdition.LIMITED,
}

EDITIONS_IN_NAV = {
    "1e": SetEdition.FIRST,
    "ue": SetEdition.UNLIMTED,
    "le": SetEdition.LIMITED,
}

EDITIONS_IN_NAV_REVERSE = {v: k for k, v in EDITIONS_IN_NAV.items()}


def sorted_editions(editions: typing.Iterable[SetEdition]) -> typing.List[SetEdition]:
    """Editions are gathered in sets, whose order changes between runs; this gives them in a fixed one."""
    return sorted(editions, key=[*SetEdition].index)


FORMATS_IN_NAV = {
    "en": "TCG",
    "na": "TCG",
    "eu": "TCG",
    "au": "TCG",
    "oc": "TCG",
    "fr": "TCG",
    "fc": "TCG",
    "de": "TCG",
    "it": "TCG",
    "pt": "TCG",
    "es": "TCG",
    "sp": "TCG",
    "jp": "OCG",
    "ja": "OCG",
    "ko": "OCG",
    "kr": "OCG",
    "tc": "OCG",
    "sc": "OCG",
    "ae": "OCG",
}

FALLBACK_LOCALES = {
    "en": "",
    "na": "en",
    "eu": "en",
    "au": "en",
    "oc": "en",
    "fc": "fr",
    "jp": "ja",
    "ae": "jp",
    "sp": "es",
    "kr": "ko",
}

REGIONAL_LOCALES = {
    "en": ["na", "eu", "oc", "au"],
}
"""Yugipedia never dates "en" itself, only its regions; "en" takes the earliest of them."""


def _locale_release_date(
    release_dates: typing.Dict[str, typing.Optional[datetime.date]], lc: str
) -> typing.Optional[datetime.date]:
    date_lc: typing.Optional[str] = lc
    while date_lc is not None:
        if release_dates.get(date_lc):
            return release_dates[date_lc]
        regional = [
            release_dates[x]
            for x in REGIONAL_LOCALES.get(date_lc, [])
            if release_dates.get(x)
        ]
        if regional:
            return min(regional)
        date_lc = FALLBACK_LOCALES.get(date_lc)
    return None


_LD_RARITIES = {
    CardRarity.ULTRA: [
        CardRarity.ULTRA,
        CardRarity.ULTRA_BLUE,
        CardRarity.ULTRA_GREEN,
        CardRarity.ULTRA_PURPLE,
    ]
}
_DL_RARITIES = {
    CardRarity.RARE: [
        CardRarity.RARE_PURPLE,
        CardRarity.RARE_RED,
        CardRarity.RARE_GREEN,
        CardRarity.RARE_BLUE,
    ]
}
_SBPR_RARITIES = {
    CardRarity.SECRET: [CardRarity.SECRET_BLUE],
    # The wiki's lists say some English ones are Prismatic Secret Rares, but their pages
    # and the colorful rare page say they're Secret Rares with blue names
    CardRarity.PRISMATICSECRET: [CardRarity.SECRET_BLUE],
}
"""The SBPR promos' Secret Rares all have blue names, though their set lists don't say so."""
_VJ_RARITIES = {CardRarity.ULTRA: [CardRarity.ULTRA_RED]}
"""V Jump Edition Ultra Rares have red names, though their set lists don't say so."""
EMBLAZONED_RARITIES = {
    CardRarity.ULTRA: CardRarity.ULTRA_EMBLAZONED,
    CardRarity.SECRET: CardRarity.SECRET_EMBLAZONED,
    CardRarity.STARLIGHT: CardRarity.STARLIGHT_EMBLAZONED,
}
"""Rarities whose cards can have an emblem or logo in their text box, like in World
Championship Limited Packs, where galleries have sections of them marked "Emblazoned"."""
MANUAL_RARITY_FIXUPS = {
    "Dragons of Legend: The Complete Series": _LD_RARITIES,
    "Legendary Duelists: Season 1": _LD_RARITIES,
    "Legendary Duelists: Season 2": _LD_RARITIES,
    "Legendary Duelists: Season 3": {
        CardRarity.ULTRA: [
            CardRarity.ULTRA,
            CardRarity.ULTRA_BLUE,
            CardRarity.ULTRA_RED,
        ]
    },
    "Battles of Legend: Chapter 1": {
        CardRarity.ULTRA: [CardRarity.ULTRA, CardRarity.ULTRA_SILVER]
    },
    "Duelist League 2010 participation cards": {
        CardRarity.RARE: [
            CardRarity.RARE_BLUE,
            CardRarity.RARE_GREEN,
            CardRarity.RARE_COPPER,
            CardRarity.RARE_WEDGEWOOD,
        ]
    },
    "Duelist League 2 participation cards": _DL_RARITIES,
    "Duelist League 3 participation cards": _DL_RARITIES,
    "Duelist League 13 participation cards": _DL_RARITIES,
    "Duelist League 14 participation cards": _DL_RARITIES,
    "Duelist League 15 participation cards": _DL_RARITIES,
    "Duelist League 16 participation cards": _DL_RARITIES,
    "Duelist League 17 participation cards": _DL_RARITIES,
    "Duelist League 18 participation cards": _DL_RARITIES,
    **{
        f"V Jump Edition{number}": _VJ_RARITIES
        # V Jump Edition 2 is left out: its cards are Duel Terminal Ultra Parallel Rares
        for number in ["", " 3", " 4", " 5", " 6", " 7", " 8", " 9", " 10"]
    },
    "Yu-Gi-Oh! Duel Monsters: The Legend of Duelist Quarter Century attendance cards": {
        CardRarity.TWENTYFIFTHSECRET: [CardRarity.TWENTYFIFTHSECRET_GREEN]
    },
    **{
        setname: _SBPR_RARITIES
        for setname in [
            "Remote Duel at Home Sweepstakes",
            "Yu-Gi-Oh! at Home Sweepstakes",
            "Palladium Oracle Mahad Sweepstakes",
            "Blue-Eyes Alternative White Dragon Sweepstakes",
            "Remote Duel Twitter Campaigns",
            "Remote Duel Giveaway Campaign",
            "Remote Duel Discord Official Server Registration Campaign",
            "Summer National General Yu-Gi-Oh! OCG Test promotional card",
            "Yu-Gi-Oh! United Duel Tournament 2020 prize card",
            "Yu-Gi-Oh! United Duel Tournament May 2021 prize card",
            "Yu-Gi-Oh! United Duel Tournament November 2021 prize card",
            "Yu-Gi-Oh! United Duel Tournament August 2022 prize card",
            "Yu-Gi-Oh! United Duel Tournament February 2023 prize card",
        ]
    },
}


def _english_name(card: Card) -> str:
    english = card.text.get(Language.ENGLISH)
    return english.name if english else ""


def _battle_pack_rarity(
    card: Card, rarity: CardRarity, description: typing.Optional[str]
) -> CardRarity:
    """Battle Pack Rares have black names, or white ones for Xyz Monsters."""
    if rarity != CardRarity.RARE:
        return rarity
    if MonsterCardType.XYZ in (card.monster_card_types or []):
        return CardRarity.RARE_WHITE
    return CardRarity.RARE_BLACK


def _number_complete_file_rarity(
    card: Card, rarity: CardRarity, description: typing.Optional[str]
) -> CardRarity:
    """Over-Hundred Numbers and their Chaos forms have red names, Future Numbers blue ones."""
    if rarity != CardRarity.ULTRA:
        return rarity
    name = _english_name(card)
    if re.match(r"Number C?10[1-7]:", name):
        return CardRarity.ULTRA_RED
    if re.match(r"Number F\d", name):
        return CardRarity.ULTRA_BLUE
    return rarity


def _quarter_century_art_collection_rarity(
    card: Card, rarity: CardRarity, description: typing.Optional[str]
) -> CardRarity:
    """The 3rd artwork of "Dark Magician Girl" has a pink name."""
    if (
        rarity == CardRarity.TWENTYFIFTHSECRET
        and _english_name(card) == "Dark Magician Girl"
        and description
        and "3rd artwork" in description
    ):
        return CardRarity.TWENTYFIFTHSECRET_PINK
    return rarity


_BLMM_EMBLAZONED_CARDS = {
    "Dragonmaid Cehrmba",
    "Lady's Dragonmaid",
    "Noh-P.U.N.K. Rising Scale",
    "P.U.N.K. JAM FEVER!",
    "Galatea-I, the Orcust Automaton",
    "Enlilgirsu, the Orcust Mekk-Knight",
    "Nurse Dragonmaid",
    "Dragonmaid Ernus",
    "Laundry Dragonmaid",
    "Dragonmaid Nudyarl",
    "Kitchen Dragonmaid",
    "Dragonmaid Tinkhec",
    "Parlor Dragonmaid",
    "Dragonmaid Lorpar",
    "Chamber Dragonmaid",
    "House Dragonmaid",
    "Dragonmaid Sheou",
    "Dragonmaid Hospitality",
    "Dragonmaid Welcome",
    "Dragonmaid Changeover",
    "Dragonmaid Downtime",
    "Dragonmaid Tidying",
    "Ukiyoe-P.U.N.K. Sharakusai",
    "Gagaku-P.U.N.K. Wa Gon",
    "Joruri-P.U.N.K. Madame Spider",
    "Noh-P.U.N.K. Ze Amin",
    "Noh-P.U.N.K. Foxy Tune",
    "Noh-P.U.N.K. Ogre Dance",
    "Noh-P.U.N.K. Deer Note",
    "Ukiyoe-P.U.N.K. Amazing Dragon",
    "P.U.N.K. JAM Dragon Drive",
    "Ukiyoe-P.U.N.K. Rising Carp",
    "P.U.N.K. JAM Extreme Session",
    "Joruri-P.U.N.K. Dangerous Gabu",
    'World Legacy - "World Crown"',
    "Orcust Brass Bombard",
    "Orcust Cymbal Skeleton",
    "Orcust Harp Horror",
    'World Legacy - "World Wand"',
    "Orcust Knightmare",
    "Girsu, the Orcust Mekk-Knight",
    "Ib the World Chalice Justiciar",
    "Dingirsu, the Orcust of the Evening Star",
    "Knightmare Phoenix",
    "Knightmare Unicorn",
    "Galatea, the Orcust Automaton",
    "Longirsu, the Orcust Orchestrator",
    "Mekk-Knight Crusadia Avramax",
    "Orcustrated Return",
    "Orcustrated Babel",
    "Orcust Crescendo",
}
"""The cards of BLMM-EN048 to BLMM-EN098, the set's 51 emblazoned Ultra Rares."""


def _monster_mayhem_rarity(
    card: Card, rarity: CardRarity, description: typing.Optional[str]
) -> CardRarity:
    """The Dragonmaid, P.U.N.K. and Orcust Ultra Rares have their archetype's emblem,
    though nothing in the set's list or gallery says so. Their Starlight Rares don't."""
    if rarity == CardRarity.ULTRA and _english_name(card) in _BLMM_EMBLAZONED_CARDS:
        return CardRarity.ULTRA_EMBLAZONED
    return rarity


def _world_championship_2026_rarity(
    card: Card, rarity: CardRarity, description: typing.Optional[str]
) -> CardRarity:
    """The list gives "Monster Reborn" a Secret and a Starlight Rare,
    but the gallery only has emblazoned ones."""
    if _english_name(card) == "Monster Reborn":
        return EMBLAZONED_RARITIES.get(rarity, rarity)
    return rarity


CARD_RARITY_FIXUPS: typing.Dict[
    str, typing.Callable[[Card, CardRarity, typing.Optional[str]], CardRarity]
] = {
    "Battle Pack: Epic Dawn": _battle_pack_rarity,
    "Battle Pack 2: War of the Giants": _battle_pack_rarity,
    "Battle Pack 3: Monster League": _battle_pack_rarity,
    "Number Complete File -Piece of Memories-": _number_complete_file_rarity,
    "Quarter Century Art Collection": _quarter_century_art_collection_rarity,
    "Battles of Legend: Monster Mayhem": _monster_mayhem_rarity,
    "Limited Pack World Championship 2026": _world_championship_2026_rarity,
}
"""Sets whose lists give some cards their base rarity though they have colored names.
Each gives a card's real rarity from its listed one and its row's description."""


def fix_card_rarity(
    setname: str,
    card: Card,
    rarity: CardRarity,
    description: typing.Optional[str] = None,
) -> CardRarity:
    fixup = CARD_RARITY_FIXUPS.get(setname)
    return fixup(card, rarity, description) if fixup else rarity


GALLERY_COLORFUL_RARES = {
    (
        "Quarter Century Art Collection",
        "Dark Magician Girl",
        CardRarity.TWENTYFIFTHSECRET,
        "AA",
    ): CardRarity.TWENTYFIFTHSECRET_PINK,
}
"""Gallery rows (set, card, rarity and alt) that show a colorful rare."""


def commonprefix(m: typing.Iterable[str]):
    "Given a list of strings, returns the longest common leading component"

    m = [*m]
    if not m:
        return ""
    s1 = min(m)
    s2 = max(m)
    for i, c in enumerate(s1):
        if c != s2[i]:
            return s1[:i]
    return s1


def _parse_month(m: str) -> int:
    try:
        return datetime.datetime.strptime(m, "%B").month
    except ValueError:
        try:
            return datetime.datetime.strptime(m, "%b").month
        except ValueError:
            return int(m)


def _parse_date(value: str) -> typing.Optional[datetime.date]:
    found_date = re.search(r"(\w+)\s+(\d+),\s*(\d+)", value)
    if found_date:
        (month, day, year) = found_date.groups()
    else:
        found_date = re.search(r"(\w+)\s+(\d+)", value)
        if found_date:
            (month, year) = found_date.groups()
            day = "1"
        else:
            found_date = re.search(r"(\d\d\d\d)", value)
            if found_date:
                (year,) = found_date.groups()
                month = "1"
                day = "1"
            else:
                return None

    try:
        return datetime.date(
            month=_parse_month(month),
            day=int(day),
            year=int(year),
        )
    except ValueError:
        return None


class ImageLocator(typing.NamedTuple):
    edition: SetEdition
    altinfo: str


class PrintingLocator(typing.NamedTuple):
    card: Card
    rarity: CardRarity
    variant: int = 0
    """A set may have a Token many times in one rarity, with a different color or art."""


class RawPrinting:
    card: Card
    code: str
    rarity: CardRarity
    image: typing.Dict[ImageLocator, str]
    image_descriptions: typing.Dict[ImageLocator, str]
    qty: int
    noabbr: bool
    variant: int
    description: typing.Optional[str]
    row_description: typing.Optional[str]
    """The description of the set list row, kept for every card, unlike `description`."""

    def __init__(
        self,
        card: Card,
        code: str,
        rarity: CardRarity,
        qty: int,
        noabbr: bool,
        variant: int = 0,
        description: typing.Optional[str] = None,
        row_description: typing.Optional[str] = None,
    ) -> None:
        self.card = card
        self.code = code
        self.rarity = rarity
        self.image = {}
        self.image_descriptions = {}
        self.qty = qty
        self.noabbr = noabbr
        self.variant = variant
        self.description = description
        self.row_description = row_description
        self.row_art_types = [get_row_art_type(row_description)]

    row_art_types: typing.List[typing.Optional["RowArt"]]
    """The art each set list row of this printing says it has, None for the normal art."""

    def locator(self) -> PrintingLocator:
        return PrintingLocator(self.card, self.rarity, self.variant)


class SkippedSetListRow(typing.NamedTuple):
    page: str
    code: str
    row: str
    reason: str


SKIPPED_SET_LIST_ROWS: typing.List[SkippedSetListRow] = []
"""Rows of set lists that gave no printing, reported at the end of an import."""

UNRESOLVED_SET_LIST_ROWS: typing.Dict[SkippedSetListRow, None] = {}
"""Rows of set lists and galleries whose card's page we asked for and didn't get yet. The
batcher never answers for a missing or invalid title, so the ones left at the end of an
import are skipped rows too."""


def skip_set_list_row(row: SkippedSetListRow, reason: str) -> None:
    row = row._replace(reason=reason)
    SKIPPED_SET_LIST_ROWS.append(row)
    logging.warning(
        f"Skipped row of {row.page} ({reason}): {row.code or '(no code)'} -- {row.row}"
    )


def report_skipped_set_list_rows() -> None:
    for row in UNRESOLVED_SET_LIST_ROWS:
        skip_set_list_row(row, "page not found")
    UNRESOLVED_SET_LIST_ROWS.clear()
    if not SKIPPED_SET_LIST_ROWS:
        return
    by_reason: typing.Dict[str, int] = {}
    for row in SKIPPED_SET_LIST_ROWS:
        by_reason[row.reason] = by_reason.get(row.reason, 0) + 1
    logging.warning(
        f"Skipped {len(SKIPPED_SET_LIST_ROWS)} rows of set lists and galleries: "
        + ", ".join(f"{n} {reason}" for reason, n in sorted(by_reason.items()))
    )
    SKIPPED_SET_LIST_ROWS.clear()


class RawLocale:
    key: str
    format: str
    editions: typing.Set[SetEdition]
    cards: typing.Dict[PrintingLocator, RawPrinting]
    date: typing.Optional[datetime.date]
    images: typing.Dict[SetEdition, str]
    db_ids: typing.List[int]

    def __init__(self, key: str, format: str) -> None:
        self.key = key
        self.format = format
        self.editions = set()
        self.cards = {}
        self.date = None
        self.images = {}
        self.db_ids = []


COLORFUL_RARES = {
    (CardRarity.RARE, "Red"): CardRarity.RARE_RED,
    (CardRarity.RARE, "Bronze"): CardRarity.RARE_COPPER,
    (CardRarity.RARE, "Copper"): CardRarity.RARE_COPPER,
    (CardRarity.RARE, "Green"): CardRarity.RARE_GREEN,
    (CardRarity.RARE, "Silver"): CardRarity.RARE_WEDGEWOOD,
    (CardRarity.RARE, "Wedgewood"): CardRarity.RARE_WEDGEWOOD,
    (CardRarity.RARE, "Blue"): CardRarity.RARE_BLUE,
    (CardRarity.RARE, "Purple"): CardRarity.RARE_PURPLE,
    (CardRarity.ULTRA, "Green"): CardRarity.ULTRA_GREEN,
    (CardRarity.ULTRA, "Blue"): CardRarity.ULTRA_BLUE,
    (CardRarity.ULTRA, "Purple"): CardRarity.ULTRA_PURPLE,
    (CardRarity.ULTRA, "Red"): CardRarity.ULTRA_RED,
    (CardRarity.ULTRA, "Silver"): CardRarity.ULTRA_SILVER,
    (CardRarity.SECRET, "Red"): CardRarity.SECRET_RED,
    (CardRarity.SECRET, "Blue"): CardRarity.SECRET_BLUE,
    **{(r1, "Emblazoned"): r2 for r1, r2 in EMBLAZONED_RARITIES.items()},
}


FALLBACK_RARITIES = {
    CardRarity.COMMON: CardRarity.SHORTPRINT,
    CardRarity.SHORTPRINT: CardRarity.COMMON,
    # Emblazoned printings aren't in set lists: their gallery rows make them instead
    **{
        r2: r1
        for (r1, alt), r2 in COLORFUL_RARES.items()
        if r2 not in EMBLAZONED_RARITIES.values()
    },
}


GENERIC_TOKEN_PAGES = {"Token", "Token (card)"}
TOKEN_COLORS = {"Black", "Blue", "Green", "Orange", "Pink", "Red", "White", "Yellow"}
TOKEN_DESCRIPTION_LINKS = {"Multiply": "Kuriboh Token"}
"""Pages a generic Token's description links to, which mean a specific Token."""


ART_DESCRIPTION_RE = re.compile(
    r"\((?:[^()]*\s)?(?<!1st )(?:art|artwork|arkana)\)|alternate arts?\b|variant art\b",
    re.IGNORECASE,
)
EXTENDED_ART_DESCRIPTION_RE = re.compile(r"extended art\b|over-?frame", re.IGNORECASE)


def get_art_type(
    label: str, description: typing.Optional[str], card: Card
) -> typing.Optional[str]:
    """Gets what kind of art a gallery row's label and description say a printing's image has."""
    if re.fullmatch(r"EA\d*", label) or (
        description and EXTENDED_ART_DESCRIPTION_RE.search(description)
    ):
        return "extended"
    if re.fullmatch(r"AA\d*|Alt", label) or (
        description and ART_DESCRIPTION_RE.search(description)
    ):
        return "alternate"
    if not label:
        return None
    if re.search(r"Style|Layout", label):
        return "style"
    if card.card_type == CardType.TOKEN:
        return "token"
    return "other"


LIST_ART_TYPES = {"extended": "EA", "alternate": "AA"}
"""The arts a set list row's description can say a printing has, with their gallery labels."""


NAMED_ART_DESCRIPTION_RE = re.compile(
    r"\(\s*([^()\s]+)\s+art(?:work)?s?\s*\)", re.IGNORECASE
)
GENERIC_ART_NAMES_RE = re.compile(
    r"new|alternat(?:e|ive)|variant|original|different|\d+(?:st|nd|rd|th)|first|second|third",
    re.IGNORECASE,
)


class RowArt(typing.NamedTuple):
    art_type: str
    label: str
    """The gallery's label for this art, or what the set list calls it, like "Stamp"
    for a "(stamp artwork)": stores tell those apart."""


def get_row_art_type(description: typing.Optional[str]) -> typing.Optional[RowArt]:
    """Gets what kind of art a set list row's description says its printing has."""
    if not description:
        return None
    if EXTENDED_ART_DESCRIPTION_RE.search(description):
        return RowArt("extended", LIST_ART_TYPES["extended"])
    if ART_DESCRIPTION_RE.search(description):
        named = NAMED_ART_DESCRIPTION_RE.search(description)
        if named and not GENERIC_ART_NAMES_RE.fullmatch(named.group(1)):
            name = named.group(1)
            return RowArt("alternate", name[0].upper() + name[1:])
        return RowArt("alternate", LIST_ART_TYPES["alternate"])
    return None


def parse_extended_art_page(raw_data: str) -> typing.Dict[str, typing.Set[str]]:
    """Gets the cards with extended art of each set from the table of the wiki's page on it."""
    result: typing.Dict[str, typing.Set[str]] = {}
    _, heading, table = raw_data.partition("== List of cards with extended art ==")
    if not heading:
        logging.warning("Could not find the list of cards with extended art")
    for row in table.split("\n|-")[1:]:
        cards = {x.strip() for x in re.findall(r'\*\s*"\[\[([^\]|]+)', row)}
        for set_title in re.findall(r"''\[\[([^\]|]+?)(?:\|[^\]]*)?\]\]''", row):
            result.setdefault(set_title.strip(), set()).update(cards)
    return result


def get_extended_art_cards(
    batcher: "YugipediaBatcher",
) -> typing.Dict[str, typing.Set[str]]:
    result: typing.Dict[str, typing.Set[str]] = {}

    @batcher.getPageContents("Extended art")
    def onGetData(raw_data: str):
        result.update(parse_extended_art_page(raw_data))

    batcher.flushPendingOperations()
    return result


def get_row_description(post_comment: str) -> typing.Optional[str]:
    """Gets the description option of a row of a set list."""
    match = re.search(r"description::\s*(.*?)\s*(?:;|//|$)", post_comment)
    return match.group(1) if match and match.group(1) else None


def get_plain_description(description: str) -> str:
    """Removes the markup, brackets and quotes around a set list row's description."""
    plain = _strip_markup(description).strip()
    if plain.startswith("(") and plain.endswith(")"):
        plain = plain[1:-1].strip()
    if len(plain) > 1 and plain.startswith('"') and plain.endswith('"'):
        plain = plain[1:-1].strip()
    return plain


def find_token_pages(db: Database, description: str) -> typing.List[str]:
    """Finds the pages of the Tokens that a generic Token's description says it is.
    A card may show two Tokens, one on each half.
    """

    def is_token(page: str) -> bool:
        card = db.cards_by_yugipedia_name.get(page)
        return card is not None and card.card_type == CardType.TOKEN

    links = [
        TOKEN_DESCRIPTION_LINKS.get(link.target.strip(), link.target.strip())
        for link in wikitextparser.parse(description).wikilinks
    ]
    pages = [link for link in links if is_token(link)]
    if pages:
        return pages

    plain = get_plain_description(description)
    candidates = [plain, f"Token ({plain})"]
    color, _, rest = plain.partition(" ")
    if color in TOKEN_COLORS and rest:
        candidates += [rest, f"{rest} Token"]
    return [candidate for candidate in candidates if is_token(candidate)][:1]


def get_token_description(
    description: str, pages: typing.List[str]
) -> typing.Optional[str]:
    """Gets what a description says about a Token, besides which Token it is."""
    rest = get_plain_description(description)
    for page in pages:
        rest = rest.replace(f'"{page}"', "").replace(page, "").strip()
    color, _, other = rest.partition(" ")
    if color in TOKEN_COLORS and other and any(other in page for page in pages):
        rest = color
    return rest if rest and not any(rest in page for page in pages) else None


REPRINT_TITLE_QUALIFIERS = {"25th Anniversary Edition"}
"""Qualifiers of set pages titled "<English name> (<qualifier>)", whose English name
is the page title, to tell them apart from the original set of the same name."""


def parse_tcg_ocg_set(
    db: Database,
    batcher: "YugipediaBatcher",
    pageid: int,
    set_: Set,
    data: wikitextparser.WikiText,
    raw_data: str,
    settable: wikitextparser.Template,
    extended_art_cards: typing.Mapping[str, typing.Set[str]] = {},
) -> bool:
    title = batcher.idsToNames[pageid]
    set_.yugipedia = ExternalIdPair(title, pageid)

    for lc, key in LOCALES.items():
        namearg = get_table_entry(settable, lc + "_name" if lc else "name")
        if not lc and not namearg:
            namearg = title
        if namearg and namearg.strip():
            namearg = _strip_markup(namearg.strip())
            set_.name[Language.normalize(key)] = namearg

    # Some reprints have the same printed name as the original set, so only the
    # title of their page tells them apart
    en_name = set_.name.get(Language.ENGLISH)
    if en_name and title in {
        f"{en_name} ({qualifier})" for qualifier in REPRINT_TITLE_QUALIFIERS
    }:
        set_.name[Language.ENGLISH] = title

    navs = [x for x in data.templates if x.name.strip().lower() == "set navigation"]
    if len(navs) > 1:
        logging.warn(f"Found set with multiple set navigation tables: {title}")

    raw_locales: typing.Dict[str, RawLocale] = {}
    packimages: typing.Dict[str, str] = {}

    def get_card(name: str, row: typing.Optional[SkippedSetListRow] = None):
        class GetCardDecorator:
            def __init__(self, callback: typing.Callable[[Card], None]) -> None:
                if row:
                    UNRESOLVED_SET_LIST_ROWS[row] = None

                @batcher.getPageID(name)
                def getID(cardid: int, cardname: str):
                    if row:
                        UNRESOLVED_SET_LIST_ROWS.pop(row, None)

                    if cardid not in db.cards_by_yugipedia_id:

                        @batcher.getPageID(name + " (card)")
                        def getID(cardid: int, cardname: str):
                            card = db.cards_by_yugipedia_id.get(cardid)
                            if not card:
                                logging.warn(
                                    f"Could not find card {cardname} (card) ({cardid})"
                                )
                                if row:
                                    skip_set_list_row(row, "card not found")
                                return
                            callback(card)

                        return
                    card = db.cards_by_yugipedia_id.get(cardid)
                    if not card:
                        logging.warn(f"Could not find card {cardname} ({cardid})")
                        if row:
                            skip_set_list_row(row, "card not found")
                        return
                    callback(card)

        return GetCardDecorator

    def addcardlist(
        setname: str, raw_locale: RawLocale, editions: typing.Set[SetEdition]
    ):
        listpagename = f"Set Card Lists:{setname} ({raw_locale.format.upper()}-{raw_locale.key.upper()})"

        @batcher.getPageContents(listpagename)
        def onGetList(raw_cardlist_data: str):
            cardlist_data = wikitextparser.parse(raw_cardlist_data)
            setlists = [
                x
                for x in cardlist_data.templates
                if x.name.lower().strip() == "set list"
            ]
            # A card can be in a set many times in one rarity, with different codes
            # (like a new artwork in another deck), so a row is only the same
            # printing as another if it has the same code
            rows_by_printing: typing.Dict[
                typing.Tuple[Card, CardRarity, typing.Union[int, str]], RawPrinting
            ] = {}

            def add_card_to_cardlist(
                name: str,
                code: str,
                rarity: CardRarity,
                qty: typing.Optional[int],
                noabbr: bool,
                variant: int,
                description: typing.Optional[str],
                row_description: typing.Optional[str],
                row: str,
            ):
                @get_card(name, SkippedSetListRow(listpagename, code, row, ""))
                def onGetCard(card: Card):
                    is_token = card.card_type == CardType.TOKEN
                    rcs: typing.List[RawPrinting] = []
                    raw_rc = RawPrinting(
                        card,
                        code,
                        fix_card_rarity(setname, card, rarity, row_description),
                        qty or 1,
                        noabbr,
                        variant if is_token else 0,
                        description if is_token else None,
                        row_description,
                    )
                    if (
                        setname in MANUAL_RARITY_FIXUPS
                        and raw_rc.rarity in MANUAL_RARITY_FIXUPS[setname]
                    ):
                        for new_rarity in MANUAL_RARITY_FIXUPS[setname][raw_rc.rarity]:
                            rcs.append(
                                RawPrinting(
                                    raw_rc.card,
                                    raw_rc.code,
                                    new_rarity,
                                    raw_rc.qty,
                                    raw_rc.noabbr,
                                    raw_rc.variant,
                                    raw_rc.description,
                                    raw_rc.row_description,
                                )
                            )
                    else:
                        rcs.append(raw_rc)

                    for rc in rcs:
                        key = (rc.card, rc.rarity, rc.variant if is_token else rc.code)
                        if key in rows_by_printing:
                            logging.debug(
                                f"Row of {listpagename} is the same printing as another: {row}"
                            )
                            # Like a normal and an extended art row with one code: the
                            # description then doesn't say which art the printing has
                            if (
                                rows_by_printing[key].row_description
                                != rc.row_description
                            ):
                                rc.row_description = None
                            rc.row_art_types = [
                                *rows_by_printing[key].row_art_types,
                                *rc.row_art_types,
                            ]
                        rows_by_printing[key] = rc

            rows_by_card: typing.Dict[
                typing.Tuple[str, CardRarity],
                typing.List[typing.Tuple[str, typing.Optional[str]]],
            ] = {}

            for setlist in setlists:
                raw_default_rarity = get_table_entry(setlist, "rarities", "C").strip()
                if not raw_default_rarity:
                    raw_default_rarity = "C"
                raw_long_default_rarities = [
                    x.strip() for x in raw_default_rarity.split(",") if x.strip()
                ]
                raw_short_default_rarities = [
                    RAIRTY_FULL_TO_SHORT.get(x.lower(), x.lower())
                    for x in raw_long_default_rarities
                ]
                default_rarities = [
                    RARITY_STR_TO_ENUM.get(x.lower())
                    or FULL_RARITY_STR_TO_ENUM.get(x.lower())
                    for x in raw_short_default_rarities
                ]
                if not default_rarities:
                    default_rarities = [CardRarity.COMMON]
                elif not all(default_rarities):
                    logging.warn(
                        f"Could not determine default rarity of {listpagename}: {raw_default_rarity}"
                    )
                    default_rarities = [CardRarity.COMMON]
                if typing.TYPE_CHECKING:
                    default_rarities = [x for x in default_rarities if x]

                raw_default_reprint_status = get_table_entry(setlist, "print")

                raw_default_qty = get_table_entry(setlist, "qty", "").strip()
                default_qty = None
                if raw_default_qty:
                    try:
                        default_qty = int(raw_default_qty)
                    except ValueError:
                        logging.warn(
                            f"Could not determine default quantity of {listpagename}: {raw_default_qty}"
                        )

                raw_options = get_table_entry(setlist, "options", "").strip()
                noabbr = "noabbr" in raw_options.lower()

                for arg in setlist.arguments:
                    if arg.positional:
                        rows = [x.strip() for x in arg.value.split("\n") if x.strip()]
                        for row in rows:
                            comment_parts = [
                                x.strip() for x in row.split("//") if x.strip()
                            ]
                            if not comment_parts:
                                continue
                            pre_comment = comment_parts[0]
                            post_comment = " // ".join(comment_parts[1:])

                            cols = [x.strip() for x in pre_comment.split(";")]

                            if not cols:
                                continue

                            col_index = 0

                            if not noabbr:
                                code = cols[col_index]
                                col_index += 1
                            else:
                                abbr_override = re.search(
                                    r"abbr::\s*([^\s;]+)", post_comment
                                )
                                if abbr_override:
                                    code = str(abbr_override.group(1))
                                else:
                                    code = ""

                            name = cols[col_index] if len(cols) > col_index else None
                            if not name:
                                skip_set_list_row(
                                    SkippedSetListRow(listpagename, code, row, ""),
                                    "no card name",
                                )
                                continue
                            name = clean_set_row_card_name(name)
                            col_index += 1

                            raw_description = get_row_description(post_comment)
                            description = None
                            names = [name]
                            if raw_description:
                                raw_description = get_table_entry(
                                    setlist, "$description", "$1"
                                ).replace("$1", raw_description)
                                # These rows only say which Token they are in their description
                                if name in GENERIC_TOKEN_PAGES:
                                    names = (
                                        find_token_pages(db, raw_description) or names
                                    )
                                description = get_token_description(
                                    raw_description, names
                                )

                            raw_rarities = (
                                [
                                    x.strip()
                                    for x in cols[col_index].split(",")
                                    if x.strip()
                                ]
                                if len(cols) > col_index
                                else []
                            )
                            rarities: typing.List[CardRarity] = []
                            for raw_rarity in raw_rarities:
                                rarity = RARITY_STR_TO_ENUM.get(
                                    raw_rarity.lower()
                                ) or FULL_RARITY_STR_TO_ENUM.get(raw_rarity.lower())
                                if not rarity:
                                    logging.warn(
                                        f"Got strange rarity in {listpagename}, in row {name}: {raw_rarity}"
                                    )
                                else:
                                    rarities.append(rarity)
                            col_index += 1

                            if raw_default_reprint_status:
                                col_index += 1

                            qty = None
                            if default_qty is not None and len(cols) > col_index:
                                raw_qty = cols[col_index]
                                if raw_qty:
                                    try:
                                        qty = int(raw_qty)
                                    except ValueError:
                                        logging.warn(
                                            f"Got strange quantity in {listpagename}, in row {name}: {raw_qty}"
                                        )
                                col_index += 1

                            for name, rarity in itertools.product(
                                names, rarities or default_rarities
                            ):
                                card_rows = rows_by_card.setdefault((name, rarity), [])
                                if (code, description) not in card_rows:
                                    card_rows.append((code, description))
                                add_card_to_cardlist(
                                    name,
                                    code,
                                    rarity,
                                    qty if qty is not None else default_qty,
                                    noabbr,
                                    card_rows.index((code, description)),
                                    description,
                                    raw_description,
                                    row,
                                )

            if not setlists:
                logging.warn(
                    f"Found set list page without set list template: {listpagename}"
                )

            batcher.flushPendingOperations()

            # Printings of a card in one rarity are told apart by the order of their codes
            codes_by_card: typing.Dict[
                typing.Tuple[Card, CardRarity], typing.List[str]
            ] = {}
            for rc in rows_by_printing.values():
                if rc.card.card_type != CardType.TOKEN:
                    codes_by_card.setdefault((rc.card, rc.rarity), []).append(rc.code)
            for rc in rows_by_printing.values():
                if rc.card.card_type != CardType.TOKEN:
                    rc.variant = sorted(codes_by_card[(rc.card, rc.rarity)]).index(
                        rc.code
                    )
                raw_locale.cards[rc.locator()] = rc
            for edition in sorted_editions(editions):
                get_gallery_data(setname, raw_locale, edition, raw_locale.key)

    def get_gallery_data(
        setname: str, raw_locale: RawLocale, edition: SetEdition, locale_code: str
    ):
        raw_locale.editions.add(edition)

        def do(galleryname: str):
            @batcher.getPageContents(galleryname)
            def onGetList(raw_gallery_data: str):
                gallery_data = wikitextparser.parse(raw_gallery_data)
                gallery_templates = [
                    x
                    for x in gallery_data.templates
                    if x.name.strip().lower() == "set gallery"
                ]
                subgallery_htmls = re.findall(
                    r"<gallery[^\n]*\n(.*?)\n</gallery>", raw_gallery_data, re.DOTALL
                )
                headings = [
                    (x.start(), x.group(1))
                    for x in re.finditer(
                        r"^=+\s*(.*?)\s*=+\s*$", raw_gallery_data, re.MULTILINE
                    )
                ]

                def get_emblazoned_printing(
                    card: Card, rarity: CardRarity, code: str
                ) -> RawPrinting:
                    """Set lists don't have emblazoned printings, so a gallery row makes one
                    from the card's other printings with its code."""
                    same_card = [x for x in raw_locale.cards.values() if x.card is card]
                    rc = next(
                        (x for x in same_card if x.rarity == rarity and x.code == code),
                        None,
                    )
                    if not rc:
                        rc = RawPrinting(
                            card,
                            code,
                            rarity,
                            1,
                            any(x.noabbr for x in same_card if x.code == code),
                            len([x for x in same_card if x.rarity == rarity]),
                        )
                        # It has no set list row
                        rc.row_art_types = []
                        raw_locale.cards[rc.locator()] = rc
                    return rc

                def add_emblazoned_printing(
                    name: str, rarity: CardRarity, code: str
                ) -> None:
                    # Even if the gallery has no image for it yet
                    @get_card(name)
                    def onGetCard(card: Card):
                        get_emblazoned_printing(card, rarity, code)

                def add_card_image(
                    name: str,
                    rarity: CardRarity,
                    alt: str,
                    image: str,
                    code: typing.Optional[str] = None,
                    description: typing.Optional[str] = None,
                    image_name: typing.Optional[str] = None,
                    row: typing.Optional[SkippedSetListRow] = None,
                ):
                    # A row can name a card by its page, like "X (Skill Card)", but the wiki
                    # names its files after the card's English name
                    if image_name is not None and "(" in re.sub(
                        r" \(card\)$", "", name
                    ):

                        @get_card(name, row)
                        def onGetName(card: Card):
                            english = card.text.get(Language.ENGLISH)
                            add_card_image(
                                name,
                                rarity,
                                alt,
                                (
                                    re.sub(r"\W", "", english.name)
                                    if english
                                    else image_name
                                )
                                + image[len(image_name) :],
                                code,
                                description,
                                row=row,
                            )

                        return

                    @batcher.getImageURL(f"File:{image}")
                    def onGetImage(url: str):
                        def onGetCard(card: Card, card_rarity: CardRarity = rarity):
                            # A gallery's row may not say which Token it is, but its code does
                            if card.card_type == CardType.TOKEN:
                                all_rcs = raw_locale.cards.values()
                                same_code = [
                                    x
                                    for x in all_rcs
                                    if x.code == code
                                    and x.card.card_type == CardType.TOKEN
                                ]
                                token_rcs = (
                                    [x for x in same_code if x.rarity == card_rarity]
                                    or same_code
                                    or [
                                        x
                                        for x in all_rcs
                                        if x.card is card and x.rarity == card_rarity
                                    ]
                                )
                                # Rows without a code are told apart by their art
                                token_rc = next(
                                    (
                                        x
                                        for x in token_rcs
                                        if alt
                                        and x.description
                                        and alt.lower() in x.description.lower()
                                    ),
                                    token_rcs[0] if token_rcs else None,
                                )
                                if token_rc:
                                    for x in token_rcs:
                                        if x.description == token_rc.description:
                                            x.image[ImageLocator(edition, alt)] = url
                                            if description:
                                                x.image_descriptions[
                                                    ImageLocator(edition, alt)
                                                ] = description
                                    return

                            if card_rarity == rarity:
                                card_rarity = fix_card_rarity(setname, card, rarity)

                            # A card may have many printings in one rarity, with different codes
                            card_rcs = [
                                x
                                for x in raw_locale.cards.values()
                                if x.card is card and x.rarity == card_rarity
                            ]
                            if (
                                not card_rcs
                                and code
                                and card_rarity in EMBLAZONED_RARITIES.values()
                            ):
                                card_rcs = [
                                    get_emblazoned_printing(card, card_rarity, code)
                                ]
                            # A set's rarity the fixups replace with another one
                            replacements = MANUAL_RARITY_FIXUPS.get(setname, {}).get(
                                card_rarity, []
                            )
                            if not card_rcs:
                                if (
                                    rarity == card_rarity
                                    and len(replacements) == 1
                                    and replacements[0] != card_rarity
                                ):
                                    onGetCard(card, replacements[0])
                                elif (
                                    rarity == card_rarity
                                    and card_rarity in FALLBACK_RARITIES
                                ):
                                    onGetCard(card, FALLBACK_RARITIES[card_rarity])
                                elif (
                                    not alt
                                ):  # some special cards, like oversized cards, should be ignored
                                    logging.warn(
                                        f"Printing in gallery {galleryname} not found in locale: {name} / {rarity.value} -- Available in {[pl.rarity.value for pl in raw_locale.cards if pl.card == card]}"
                                    )
                            else:
                                rc = next(
                                    (x for x in card_rcs if code and x.code == code),
                                    card_rcs[0],
                                )
                                rc.image[ImageLocator(edition, alt)] = url
                                if description:
                                    rc.image_descriptions[
                                        ImageLocator(edition, alt)
                                    ] = description

                        @get_card(name, row)
                        def do(card: Card):
                            onGetCard(card)

                for gallery in gallery_templates:
                    # A section's heading can say what kind of art all of its rows have
                    heading = next(
                        (x for pos, x in reversed(headings) if pos < gallery.span[0]),
                        "",
                    )
                    section_description = (
                        heading
                        if EXTENDED_ART_DESCRIPTION_RE.search(heading)
                        or ART_DESCRIPTION_RE.search(heading)
                        else None
                    )
                    default_abbr = get_table_entry(gallery, "abbr", "").strip()

                    raw_default_rarity = (
                        get_table_entry(gallery, "rarities", "").strip()
                        or get_table_entry(gallery, "rarity", "").strip()
                    )
                    if not raw_default_rarity:
                        raw_default_rarity = "C"
                    raw_short_default_rarity = RAIRTY_FULL_TO_SHORT.get(
                        raw_default_rarity.lower(), raw_default_rarity.lower()
                    )
                    default_rarity = RARITY_STR_TO_ENUM.get(
                        raw_short_default_rarity.lower()
                    ) or FULL_RARITY_STR_TO_ENUM.get(raw_short_default_rarity.lower())
                    if not default_rarity:
                        logging.warn(
                            f"Could not determine default rarity of {galleryname}: {raw_default_rarity}"
                        )
                        default_rarity = CardRarity.COMMON

                    default_alt = get_table_entry(gallery, "alt", "").strip()

                    for arg in gallery.arguments:
                        if arg.positional:
                            rows = [
                                x.strip() for x in arg.value.split("\n") if x.strip()
                            ]
                            for row in rows:
                                comment_parts = [
                                    x.strip() for x in row.split("//") if x.strip()
                                ]
                                if not comment_parts:
                                    continue
                                pre_comment = comment_parts[0]
                                post_comment = " // ".join(comment_parts[1:])
                                abbr_override = re.search(
                                    r"abbr::\s*([^\s;]+)", post_comment
                                )
                                file_override = re.search(
                                    r"file::\s*([^\s;]+)", post_comment
                                )
                                ext_override = re.search(
                                    r"extension::\s*([^\s;]+)", post_comment
                                )

                                cols = [x.strip() for x in pre_comment.split(";")]

                                if not cols:
                                    continue

                                col_index = 0

                                code = default_abbr if default_abbr else None
                                if not default_abbr and len(cols) > col_index:
                                    code = cols[col_index]
                                    col_index += 1
                                if abbr_override:
                                    code = str(abbr_override.group(1))

                                if len(cols) > col_index:
                                    name = clean_set_row_card_name(cols[col_index])
                                    col_index += 1
                                else:
                                    continue

                                rarity = default_rarity
                                raw_rarity = raw_default_rarity
                                if len(cols) > col_index:
                                    col_rarity = cols[col_index]
                                    if col_rarity:
                                        raw_rarity = col_rarity
                                        rarity_override = RARITY_STR_TO_ENUM.get(
                                            raw_rarity.lower()
                                        ) or FULL_RARITY_STR_TO_ENUM.get(
                                            raw_rarity.lower()
                                        )
                                        if rarity_override:
                                            rarity = rarity_override
                                    col_index += 1

                                raw_alt = default_alt or ""
                                if len(cols) > col_index:
                                    raw_alt = cols[col_index]
                                    col_index += 1

                                colorful_rare_selector = (rarity, raw_alt)
                                set_colorful_rare_selector = (
                                    setname,
                                    name,
                                    rarity,
                                    raw_alt,
                                )
                                if colorful_rare_selector in COLORFUL_RARES:
                                    rarity = COLORFUL_RARES[colorful_rare_selector]
                                    alt = ""
                                elif (rarity, default_alt) in COLORFUL_RARES:
                                    # A row of a section of colorful rares, like an
                                    # alternate art in the emblazoned ones
                                    rarity = COLORFUL_RARES[(rarity, default_alt)]
                                    alt = raw_alt
                                elif (
                                    set_colorful_rare_selector in GALLERY_COLORFUL_RARES
                                ):
                                    rarity = GALLERY_COLORFUL_RARES[
                                        set_colorful_rare_selector
                                    ]
                                    alt = ""
                                else:
                                    alt = raw_alt
                                if code and rarity in EMBLAZONED_RARITIES.values():
                                    add_emblazoned_printing(name, rarity, code)

                                image_name = None
                                if file_override:
                                    image = file_override.group(1)
                                else:
                                    # The file of "Token (card)" is named "Token-..."
                                    image_name = re.sub(
                                        r"\W", r"", re.sub(r" \(card\)$", "", name)
                                    )
                                    image = image_name
                                    if code:
                                        code_before_dash = re.match(r"[^\-]+", code)
                                        if code_before_dash:
                                            image += f"-{code_before_dash.group(0)}"
                                    image += f"-{raw_locale.key.upper()}"
                                    if raw_rarity:
                                        rarity_code = RAIRTY_FULL_TO_SHORT.get(
                                            raw_rarity.lower()
                                        )
                                        if rarity_code:
                                            image += f"-{rarity_code}"
                                        else:
                                            image += f"-{raw_rarity}"
                                            logging.warn(
                                                f"Could not decipher rarity code for {name} in {galleryname}: {raw_rarity}"
                                            )
                                    ed_str = EDITIONS_IN_NAV_REVERSE[edition].upper()
                                    if "-" + ed_str in galleryname:
                                        image += f"-{ed_str}"
                                    if raw_alt:
                                        image += f"-{raw_alt}"
                                    if ext_override:
                                        image += f".{ext_override.group(1)}"
                                    else:
                                        image += ".png"

                                add_card_image(
                                    name,
                                    rarity,
                                    alt,
                                    image,
                                    code,
                                    get_row_description(
                                        re.sub(
                                            r"description\s*::",
                                            "description::",
                                            post_comment,
                                        )
                                    )
                                    or section_description,
                                    image_name,
                                    SkippedSetListRow(galleryname, code or "", row, ""),
                                )

                for subgallery in subgallery_htmls:
                    lines = [x.strip() for x in subgallery.split("\n") if x.strip()]
                    for line in lines:
                        parsed_line = wikitextparser.parse(line)
                        if len(parsed_line.wikilinks) < 3:
                            logging.warn(
                                f"Found strange subgallery line in {galleryname}: {line}"
                            )
                        else:
                            raw_image = re.match(r"\s*([^\|\s]+)", line)
                            if raw_image:
                                image = str(raw_image.group(1))
                            else:
                                image = ""

                            (codelink, raritylink, namelink, *_) = parsed_line.wikilinks
                            rarity = RARITY_STR_TO_ENUM.get(
                                raritylink.target.strip().lower()
                            ) or FULL_RARITY_STR_TO_ENUM.get(
                                raritylink.target.strip().lower()
                            )
                            if not rarity:
                                logging.warn(
                                    f"Found strange rarity in subgallery in {galleryname}: {raritylink.target}"
                                )
                                continue
                            name = namelink.target.strip()
                            add_card_image(name, rarity, "", image)

                if not gallery_templates and not subgallery_htmls:
                    logging.warn(f"No gallery tables found in {galleryname}!")

        do(
            f"Set Card Galleries:{setname} ({raw_locale.format.upper()}-{raw_locale.key.upper()}-{EDITIONS_IN_NAV_REVERSE[edition].upper()})"
        )
        do(
            f"Set Card Galleries:{setname} ({raw_locale.format.upper()}-{raw_locale.key.upper()})"
        )

    def parse_packimage_line(line: str):
        imagename = re.match(r"\S+", line)
        if imagename:
            gallery_links = [
                link.target.strip()
                for link in wikitextparser.parse(line).wikilinks
                if link.target.strip().lower().startswith("set card galleries:")
            ]

            @batcher.getImageURL("File:" + imagename.group(0))
            def onImage(url: str):
                for gallery_link in gallery_links:
                    # Match (TCG-XX-YY) or (OCG-XX) at the end of the link (before pipe or end of string)
                    # Avoids matching parentheses in the set name like "(All-Foil Edition)"
                    lc = re.search(
                        r"\((?:TCG|OCG)\-([A-Z]{2}(?:\-[A-Z0-9]+)?)\)(?:\s*(?:\||$))",
                        gallery_link,
                    )
                    if lc:
                        packimages[lc.group(1).lower()] = url

    # Parse gallery HTML early to extract locale/edition info for upcoming TCG releases
    # This must happen BEFORE processing navs so that galleries dict can be populated correctly
    packimages_html = re.search(
        r"<gallery[^\n]*\n(.*?)\n</gallery>", raw_data, re.DOTALL
    )
    gallery_lines = []
    gallery_locale_editions = (
        []
    )  # List of (locale_code, edition_code) tuples from gallery
    if packimages_html:
        gallery_lines = [
            x.strip() for x in packimages_html.group(1).split("\n") if x.strip()
        ]
        for gallery_line in gallery_lines:
            # Extract locale/edition info from gallery links
            gallery_wikilinks = [
                link.target.strip()
                for link in wikitextparser.parse(gallery_line).wikilinks
                if link.target.strip().lower().startswith("set card galleries:")
            ]
            for gallery_link in gallery_wikilinks:
                # Extract locale and edition from gallery link like "(TCG-FR-1E)" or "(TCG-FR-1E)|text"
                # Match before pipe or end of string to handle both cases
                gallery_match = re.search(
                    r"\((TCG|OCG)\-([A-Z]{2})\-?([A-Z0-9]+)?\)(?:\s*(?:\||$))",
                    gallery_link,
                )
                if gallery_match:
                    locale_code = gallery_match.group(2).lower()
                    edition_code = (
                        gallery_match.group(3).lower()
                        if gallery_match.group(3)
                        else "ue"
                    )
                    gallery_locale_editions.append((locale_code, edition_code))

    galleries: typing.Dict[str, typing.List[str]] = {}

    release_dates = {
        locale: _parse_date(_strip_markup(arg.value.strip()))
        for arg in settable.arguments
        if arg.name.strip()[-(len(RELDATE_SUFFIX) - 1) :] == RELDATE_SUFFIX[1:]
        for locale in arg.name.strip()[: -len(RELDATE_SUFFIX)].split("/")
    }

    for nav in navs:
        lists = [
            x.strip().lower()
            for x in get_table_entry(nav, "lists", "").split(",")
            if x.strip()
        ]
        galleries = {}
        setname = title
        # Strip Yugipedia disambiguation suffixes before building card list page names.
        # e.g. "Ghosts From the Past (set)" → "Ghosts From the Past"
        # so the lookup becomes "Set Card Lists:Ghosts From the Past (TCG-EN)" (correct)
        # instead of "Set Card Lists:Ghosts From the Past (set) (TCG-EN)" (missing).
        # Same for regional sets, e.g. "Tournament Pack 2024 Vol.1 (OCG-AE)",
        # and early OCG sets, e.g. "Labyrinth of Nightmare (Japanese)" (OCG-JP).
        for suffix in (
            " (set)",
            " (TCG)",
            " (OCG)",
            " (Asian-English)",
            " (Simplified Chinese)",
            " (Korean)",
            " (Japanese)",
        ):
            if setname.endswith(suffix):
                setname = setname[: -len(suffix)]
                break

        for arg in nav.arguments:
            if arg.positional and arg.name == "0":
                # alternate set name
                setname = arg.value.strip()
            if arg.name.endswith("_galleries") and all(
                not arg.name.startswith(x) for x in EDITIONS_IN_NAV
            ):
                logging.warn(
                    f"Found gallery argument for unknown edition in {title}: {arg.name}"
                )

        for edition in EDITIONS_IN_NAV:
            galleries[edition] = [
                x.strip().lower()
                for x in get_table_entry(nav, f"{edition}_galleries", "").split(",")
                if x.strip()
            ]

        # Add locale/edition info from gallery HTML to populate galleries dict
        # This ensures upcoming TCG sets (with images but no card lists) get their editions
        for locale_code, edition_code in gallery_locale_editions:
            if edition_code in galleries and locale_code not in galleries[edition_code]:
                galleries[edition_code].append(locale_code)

        if not lists and not galleries:
            logging.warn(f"Found set without card lists or galleries: {title}")

        all_lcs = {lc for lc in [*lists, *[y for x in galleries.values() for y in x]]}
        for lc in all_lcs:
            if lc not in FORMATS_IN_NAV:
                logging.warn(f"Unknown locale in {title}: {lc}")
            else:
                raw_locale = RawLocale(lc, FORMATS_IN_NAV[lc])
                raw_locales[lc] = raw_locale

                db_lc = lc
                while db_lc is not None:
                    dbarg = get_table_entry(
                        settable, db_lc + DBID_SUFFIX if db_lc else DBID_SUFFIX[1:]
                    )
                    if dbarg:
                        raw_ids = [
                            x.strip()
                            for x in dbarg.replace("*", "").split("\n")
                            if x.strip()
                        ]
                        for raw_id in raw_ids:
                            try:
                                raw_locale.db_ids.append(int(raw_id))
                            except ValueError:
                                if raw_id != "none":
                                    logging.warn(
                                        f"Found bad konami ID in {title}: {raw_id}"
                                    )
                        break
                    db_lc = FALLBACK_LOCALES.get(db_lc)

                raw_locale.date = _locale_release_date(release_dates, lc)

                # Parse card list if available (for released sets)
                # If no card list yet, still continue to parse galleries (for upcoming TCG releases)
                if any(x.lower() == lc for x in lists):
                    addcardlist(
                        setname,
                        raw_locale,
                        {
                            EDITIONS_IN_NAV[ec]
                            for ec, lcs in galleries.items()
                            if lc in lcs
                        },
                    )
                else:
                    # No card list yet, but add editions from galleries to enable pack image parsing
                    for ec, lcs in galleries.items():
                        if lc in lcs:
                            raw_locale.editions.add(EDITIONS_IN_NAV[ec])

    if not navs:
        # No {{Set Navigation}} yet (e.g. a newly created +1 Expansion Pack).
        # Build minimal raw_locales from {{Infobox set}} fields so the set is
        # registered with its name and DB IDs even before a card list exists.
        for lc, fmt in FORMATS_IN_NAV.items():
            has_dbid = bool(get_table_entry(settable, lc + DBID_SUFFIX))
            has_date = bool(get_table_entry(settable, lc + RELDATE_SUFFIX))
            if has_dbid or has_date:
                raw_locale = RawLocale(lc, fmt)
                if has_dbid:
                    dbarg = get_table_entry(settable, lc + DBID_SUFFIX)
                    for raw_id in [
                        x.strip()
                        for x in dbarg.replace("*", "").split("\n")
                        if x.strip()
                    ]:
                        try:
                            raw_locale.db_ids.append(int(raw_id))
                        except ValueError:
                            if raw_id != "none":
                                logging.warn(
                                    f"Found bad konami ID in {title}: {raw_id}"
                                )
                raw_locale.date = _locale_release_date(release_dates, lc)
                raw_locales[lc] = raw_locale
        if not raw_locales:
            logging.warn(f"Found set without set navigation table: {title}")
            return False
        logging.info(
            f"Imported set '{title}' from infobox only (no Set Navigation found)."
        )

    if not raw_locales:
        logging.warn(f"Found set without locales: {title}")
        return False

    # Parse gallery HTML again to extract image URLs into packimages dict
    # (galleries dict was already populated earlier)
    if packimages_html:
        for gallery_line in gallery_lines:
            parse_packimage_line(gallery_line)

    batcher.flushPendingOperations()

    # Fallback: Add editions from galleries if not already added
    # This handles cases where card list pages don't exist yet (upcoming TCG releases)
    # but gallery images are available
    for raw_locale in raw_locales.values():
        if (
            not raw_locale.editions
        ):  # Only add if no editions were added by addcardlist()
            for ec, lcs in galleries.items():
                if raw_locale.key in lcs:
                    raw_locale.editions.add(EDITIONS_IN_NAV[ec])

    old_printing_ids: typing.Dict[PrintingLocator, uuid.UUID] = {}
    # Other cards than Tokens keep their IDs by their code, as a card's other
    # printings in the same rarity can come and go
    old_ids_by_suffix: typing.Dict[
        typing.Tuple[Card, CardRarity, typing.Optional[str]], uuid.UUID
    ] = {}
    old_ids_by_card: typing.Dict[
        typing.Tuple[Card, CardRarity], typing.Set[uuid.UUID]
    ] = {}
    old_suffixes: typing.Dict[uuid.UUID, typing.Optional[str]] = {}
    for c in set_.contents:
        token_rows: typing.Dict[typing.Tuple[Card, CardRarity], int] = {}
        for p in sorted(c.cards, key=lambda p: p.suffix or ""):
            rarity = p.rarity or CardRarity.COMMON
            if p.card.card_type == CardType.TOKEN:
                variant = token_rows.get((p.card, rarity), 0)
                token_rows[(p.card, rarity)] = variant + 1
                old_printing_ids[PrintingLocator(p.card, rarity, variant)] = p.id
            else:
                old_ids_by_suffix[(p.card, rarity, p.suffix)] = p.id
                old_ids_by_card.setdefault((p.card, rarity), set()).add(p.id)
                old_suffixes[p.id] = p.suffix
    new_printing_ids: typing.Dict[
        typing.Tuple[Card, CardRarity, typing.Optional[str]], uuid.UUID
    ] = {}

    def get_printing_id(
        raw_locale: RawLocale, rc: RawPrinting, prefix: str
    ) -> uuid.UUID:
        if rc.card.card_type == CardType.TOKEN:
            return old_printing_ids.get(rc.locator()) or uuid.uuid4()

        def get_suffix(x: RawPrinting) -> typing.Optional[str]:
            return None if x.noabbr else x.code[len(prefix) :]

        suffix = get_suffix(rc)
        old_id = old_ids_by_suffix.get((rc.card, rc.rarity, suffix))
        if old_id:
            return old_id
        # A printing whose rarity the fixups replace keeps the ID it had under the old
        # one, unless another printing still has that rarity and code
        for old_rarity in CardRarity:
            if old_rarity == rc.rarity:
                continue
            replaced = MANUAL_RARITY_FIXUPS.get(title, {}).get(old_rarity) == [
                rc.rarity
            ] or (
                fix_card_rarity(title, rc.card, old_rarity, rc.row_description)
                == rc.rarity
            )
            old_id = old_ids_by_suffix.get((rc.card, old_rarity, suffix))
            if (
                replaced
                and old_id
                and not any(
                    x.card is rc.card
                    and x.rarity == old_rarity
                    and get_suffix(x) == suffix
                    for x in raw_locale.cards.values()
                )
            ):
                return old_id
        # If codes changed, the IDs no printing has kept go to the printings
        # with new codes, both in the order of their codes
        others = [
            x
            for x in raw_locale.cards.values()
            if x.card is rc.card and x.rarity == rc.rarity
        ]
        kept_ids = {
            old_ids_by_suffix.get((x.card, x.rarity, get_suffix(x))) for x in others
        }
        unkept_ids = sorted(
            old_ids_by_card.get((rc.card, rc.rarity), set()) - kept_ids,
            key=lambda x: (old_suffixes[x] or "", str(x)),
        )
        new_suffixes = sorted(
            {
                get_suffix(x) or ""
                for x in others
                if (x.card, x.rarity, get_suffix(x)) not in old_ids_by_suffix
            }
        )
        i = new_suffixes.index(suffix or "")
        if i < len(unkept_ids):
            return unkept_ids[i]
        return new_printing_ids.setdefault((rc.card, rc.rarity, suffix), uuid.uuid4())

    set_.locales.clear()
    set_.contents.clear()

    raw_printings_to_content: typing.Dict[
        typing.Tuple[PrintingLocator, ...], SetContents
    ] = {}
    raw_printings_to_printings: typing.Dict[
        SetContents, typing.Dict[PrintingLocator, CardPrinting]
    ] = {}

    def get_main_art_type(
        raw_locale: RawLocale, rc: RawPrinting, il: ImageLocator
    ) -> typing.Optional[str]:
        # The wiki says all Grand Master Rares are extended arts
        if rc.rarity == CardRarity.GRANDMASTER:
            return "extended"
        art_type = get_art_type(il.altinfo, rc.image_descriptions.get(il), rc.card)
        if art_type and art_type != "other":
            return art_type
        # The set list can say a row is an extended art when its gallery and file don't,
        # like for cards printed only with extended art in the set, unless the gallery
        # marks another of the printing's images as the extended art
        if (
            rc.row_description
            and EXTENDED_ART_DESCRIPTION_RE.search(rc.row_description)
            and not any(
                get_art_type(x.altinfo, rc.image_descriptions.get(x), rc.card)
                == "extended"
                for x in rc.image
            )
        ):
            return "extended"
        # If a card's in the wiki's list for this set, nothing says which of its
        # images is the extended art, and it has only one printing, it must be that one
        if (
            not {x.name for x in rc.card.yugipedia_pages or []}
            & extended_art_cards.get(title, set())
            or sum(x.card is rc.card for x in raw_locale.cards.values()) != 1
        ):
            return None
        for other_locale in raw_locales.values():
            for other in other_locale.cards.values():
                if other.card is rc.card and any(
                    get_art_type(x.altinfo, other.image_descriptions.get(x), rc.card)
                    == "extended"
                    for x in other.image
                ):
                    return None
        return "extended"

    def get_gallery_art_types(rcl: PrintingLocator) -> typing.Optional[typing.Set[str]]:
        """The arts the galleries show for a printing in any locale, or None without images."""
        result: typing.Optional[typing.Set[str]] = None
        for raw_locale in raw_locales.values():
            rc = raw_locale.cards.get(rcl)
            if rc is None or not rc.image:
                continue
            result = result or set()
            for il in rc.image:
                result.add(
                    get_art_type(il.altinfo, rc.image_descriptions.get(il), rc.card)
                    or ""
                )
        return result

    def get_row_arts(
        rcl: PrintingLocator,
    ) -> typing.Tuple[bool, typing.Dict[RowArt, int]]:
        """Whether a printing has a set list row with the normal art, and how many rows
        of each other art it has. Lists that say nothing of its arts don't count: some
        locales' lists don't have the descriptions others have."""
        has_normal = False
        counts: typing.Dict[RowArt, int] = {}
        for raw_locale in raw_locales.values():
            rc = raw_locale.cards.get(rcl)
            if rc is None:
                continue
            if any(rc.row_art_types):
                has_normal = has_normal or None in rc.row_art_types
            for art_type in {x for x in rc.row_art_types if x}:
                counts[art_type] = max(
                    counts.get(art_type, 0), rc.row_art_types.count(art_type)
                )
        return has_normal, counts

    def get_same_code_printings(
        rcl: PrintingLocator, from_list: bool
    ) -> typing.Set[PrintingLocator]:
        """The card's other printings with a printing's code, from set list rows or not."""
        result: typing.Set[PrintingLocator] = set()
        for raw_locale in raw_locales.values():
            rc = raw_locale.cards.get(rcl)
            if rc is None:
                continue
            for x in raw_locale.cards.values():
                if (
                    x is not rc
                    and x.card is rc.card
                    and x.code == rc.code
                    and bool(x.row_art_types) == from_list
                ):
                    result.add(x.locator())
        return result

    def get_list_arts(
        rcl: PrintingLocator,
    ) -> typing.Tuple[
        typing.Optional[str], typing.Optional[str], typing.List[typing.Dict[str, str]]
    ]:
        """Gets what arts the set lists say a printing has, whether there are images or not:
        its own art type and what the list calls it, if all its rows have one, and its
        other arts."""
        if rcl.card.card_type == CardType.TOKEN:
            return None, None, []
        # The wiki says all Grand Master Rares are extended arts
        if rcl.rarity == CardRarity.GRANDMASTER:
            return "extended", None, []
        has_normal, counts = get_row_arts(rcl)
        gallery_art_types = get_gallery_art_types(rcl)
        # Lists put the arts of printings only galleries have, like emblazoned
        # alternate arts, on the printing with their code that the list has: the
        # galleries say which one they belong to
        if not counts and not has_normal:
            for other in get_same_code_printings(rcl, True):
                other_art_types = get_gallery_art_types(other)
                other_has_normal, other_counts = get_row_arts(other)
                for art, n in other_counts.items():
                    if (
                        art.art_type in (gallery_art_types or ())
                        and other_art_types is not None
                        and art.art_type not in other_art_types
                    ):
                        counts[art] = max(counts.get(art, 0), n)
                        has_normal = has_normal or other_has_normal
        elif gallery_art_types is not None:
            others = get_same_code_printings(rcl, False)
            for art in [*counts]:
                if art.art_type not in gallery_art_types and any(
                    art.art_type in (get_gallery_art_types(x) or ()) for x in others
                ):
                    del counts[art]
        arts = [
            {"artType": art.art_type, "label": art.label + (str(i + 1) if i else "")}
            for art in sorted(counts)
            for i in range(counts[art])
        ]
        if has_normal or not arts:
            return None, None, arts
        # The gallery's labels say nothing more than the art type
        label: typing.Optional[str] = arts[0]["label"]
        if label == LIST_ART_TYPES[arts[0]["artType"]]:
            label = None
        return arts[0]["artType"], label, arts[1:]

    # Some wiki locales share one of ours, like Japanese-Asian prints ("ja") and
    # Japanese ones ("jp"): the one named like ours comes first and wins
    def raw_locale_order(raw_locale: RawLocale) -> typing.Tuple[bool, str]:
        return (
            Locale.normalize(raw_locale.key).value != raw_locale.key,
            raw_locale.key,
        )

    for raw_locale in sorted(raw_locales.values(), key=raw_locale_order):
        fmt = Format(raw_locale.format.lower())
        editions = sorted_editions(raw_locale.editions)

        for edition in editions:
            image = packimages.get(
                f"{raw_locale.key}-{EDITIONS_IN_NAV_REVERSE[edition]}"
            ) or packimages.get(raw_locale.key)
            if image:
                raw_locale.images[edition] = image

        # Calculate prefix only if there are cards (card list exists)
        prefix = None
        if raw_locale.cards:
            # Some rows have no code, which shouldn't stop the others having a prefix
            prefix = commonprefix(c.code for c in raw_locale.cards.values() if c.code)
            prefixfixer = re.match(r"[^\-]+\-\D*", prefix)
            if prefixfixer:
                prefix = prefixfixer.group(0)

        new_locale = SetLocale(
            key=Locale.normalize(raw_locale.key),
            language=LOCALES.get(raw_locale.key, raw_locale.key),
            editions=[*editions],
            formats=[fmt],
            image=[*raw_locale.images.values(), None][0],
            date=raw_locale.date,
            prefix=(
                None
                if not raw_locale.cards
                or all(rc.noabbr for rc in raw_locale.cards.values())
                else prefix
            ),
            db_ids=raw_locale.db_ids,
        )
        locale = set_.locales.setdefault(new_locale.key, new_locale)
        if locale is not new_locale:
            # Keep what the first one has, and add what only this one has
            for edition in new_locale.editions:
                if edition not in locale.editions:
                    locale.editions.append(edition)
            if fmt not in locale.formats:
                locale.formats.append(fmt)
            locale.image = locale.image or new_locale.image
            locale.date = locale.date or new_locale.date
            locale.prefix = locale.prefix or new_locale.prefix
            locale.db_ids = locale.db_ids or new_locale.db_ids
        # Printings of the same card and rarity share an ID across contents
        taken_printings = {
            (edition, printing.id)
            for edition, images in locale.card_images.items()
            for printing in images
        }

        # Only create SetContents if there are cards (card list exists)
        # Locales without card lists (upcoming releases) will only have the pack image
        if raw_locale.cards:
            ptc_key = tuple(raw_locale.cards)
            if ptc_key in raw_printings_to_content:
                content = raw_printings_to_content[ptc_key]
                if not any(x is locale for x in content.locales):
                    content.locales.append(locale)
                for edition in editions:
                    if edition not in content.editions:
                        content.editions.append(edition)
                if fmt not in content.formats:
                    content.formats.append(fmt)
            else:
                content = SetContents(
                    locales=[locale],
                    editions=[*editions],
                    formats=[fmt],
                    image=[*raw_locale.images.values(), None][0],
                )
                raw_printings_to_printings[content] = {}
                for rc in raw_locale.cards.values():
                    rcl = rc.locator()
                    if rcl in raw_printings_to_printings[content]:
                        logging.warn(
                            f"Found mutliple printings with the same code and rarity in the same locale in {title}: {rcl.card.text[Language.ENGLISH].name} / {rcl.rarity.value}"
                        )
                        continue
                    art_type, art_label, variants = get_list_arts(rcl)
                    printing = CardPrinting(
                        id=get_printing_id(raw_locale, rc, prefix or ""),
                        card=rc.card,
                        rarity=rc.rarity,
                        suffix=None if rc.noabbr else rc.code[len(prefix) :],
                        replica=any(il.altinfo.lower() == "rp" for il in rc.image),
                        qty=rc.qty,
                        description=rc.description,
                        art_type=art_type,
                        art_label=art_label,
                        variants=variants,
                    )
                    raw_printings_to_printings[content][rcl] = printing
                    content.cards.append(printing)

                set_.contents.append(content)

            for edition in editions:
                locale.card_images.setdefault(edition, {})
                for rc in raw_locale.cards.values():
                    ils = [il for il in rc.image if il.edition == edition]
                    if ils:
                        printing = raw_printings_to_printings[content][rc.locator()]
                        if (edition, printing.id) in taken_printings:
                            continue
                        # The main image is the normal art, if it has one
                        il = next((x for x in ils if not x.altinfo), ils[0])
                        locale.card_images[edition][printing] = rc.image[il]
                        art_type = get_main_art_type(raw_locale, rc, il)
                        if art_type:
                            locale.card_art_types.setdefault(edition, {})[
                                printing
                            ] = art_type
                        variants = [
                            {
                                "label": x.altinfo,
                                "artType": get_art_type(
                                    x.altinfo, rc.image_descriptions.get(x), rc.card
                                ),
                                "image": rc.image[x],
                            }
                            for x in sorted(ils, key=lambda x: x.altinfo)
                            if x.altinfo
                        ]
                        if variants:
                            locale.card_variants.setdefault(edition, {})[
                                printing
                            ] = variants

    return True


MD_DISAMBIG_SUFFIX = " (Master Duel)"
DL_DISAMBIG_SUFFIX = " (Duel Links)"
DL_RUSH_SUFFIX = "(Duel Links Rush Duel)"
ARCHETYPE_DISAMBIG_SUFFIX = " (archetype)"
SERIES_DISAMBIG_SUFFIX = " (series)"


def strip_invisible_chars(text: str) -> str:
    """Removes text direction marks, which set lists sometimes have after a card's name."""
    return re.sub("[\u200e\u200f\u202a-\u202e]", "", text)


def clean_set_row_card_name(name: str) -> str:
    """Gets the title of a card's page from its name in a row of a set list or gallery.

    Rows escape "=" as "{{=}}", and can have a "#" the page's title can't have: the page of
    "Jinzo #7" is "Jinzo 7".
    """
    return strip_invisible_chars(name.replace("{{=}}", "=").replace("#", "")).strip()


def get_dl_row_card_name(row: str) -> str:
    """Gets the name of the base card from a row of a Duel Links set list."""
    # Drop row options, e.g. "Card (Duel Links) //rarity::[[Common|Normal]]"
    cardname = strip_invisible_chars(row.split(";")[0]).split("//")[0].strip()
    # Replace {{=}} (MediaWiki template for literal "=") with actual "="
    cardname = cardname.replace("{{=}}", "=")
    # Strip any "(Duel Links...)" variant: (Duel Links), (Duel Links 2nd),
    # (Duel Links card), etc. - we always want the base TCG/OCG card.
    return re.sub(r"\s*\(Duel Links[^)]*\)$", "", cardname)


def is_rush_duel_dl_set(
    db: Database, setlists: typing.List[wikitextparser.Template]
) -> bool:
    """Rush Duel cards aren't in the database, so most rows of these sets match nothing, and the rest are other cards of the same name."""
    rows = [
        row.strip()
        for setlist in setlists
        for arg in setlist.arguments
        if arg.positional
        for row in arg.value.split("\n")
        if row.strip(" ;")
    ]
    n_real = sum(
        1
        for row in rows
        if DL_RUSH_SUFFIX not in row
        and find_set_card_by_name(db, get_dl_row_card_name(row))
    )
    return n_real * 2 < len(rows)


def find_set_card_by_name(db: Database, cardname: str) -> typing.Optional[Card]:
    """Finds the card a video game set's row means, if its page can't be resolved."""
    # The page title comes first: "Call of the Haunted" also has a Skill Card
    return (
        db.cards_by_yugipedia_name.get(cardname)
        or db.cards_by_en_name.get(cardname)
        or db.cards_by_normalized_en_name.get(normalize_card_name(cardname))
    )


def get_md_update_log_cards(
    title: str, raw_data: str, raw_list: str
) -> typing.List[str]:
    """Applies the "Updates" log of a set's page to its "Set Card Lists:" table."""
    cards = {x: None for x in re.findall(r'"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]"', raw_list)}

    log = re.search(r"^==\s*Updates\s*==$(.*?)(?=^==[^=]|\Z)", raw_data, re.M | re.S)
    n_added, n_removed = 0, 0
    for action, n, names in re.findall(
        r"(Added|Removed) (\d+) cards? \((.*?)\)(?=\.|$)",
        log.group(1) if log else "",
        re.M,
    ):
        for name in re.findall(r"\[\[([^\]|]+)", names):
            if action == "Added":
                cards[name] = None
            else:
                cards.pop(name, None)
        if action == "Added":
            n_added += int(n)
        else:
            n_removed += int(n)

    n_release = re.search(r"this pack had (\d+) cards", raw_data)
    if not n_release or int(n_release[1]) + n_added - n_removed != len(cards):
        logging.warning(
            f"Update log of {title} doesn't add up: {n_release and n_release[1]} on release, +{n_added}, -{n_removed}, but found {len(cards)} cards"
        )
    return [*cards]


def parse_md_set(
    db: Database,
    batcher: "YugipediaBatcher",
    pageid: int,
    set_: Set,
    data: wikitextparser.WikiText,
    raw_data: str,
    settable: wikitextparser.Template,
) -> bool:
    title = batcher.idsToNames[pageid]
    set_.name[Language.ENGLISH] = (
        title[: -len(MD_DISAMBIG_SUFFIX)]
        if title.endswith(MD_DISAMBIG_SUFFIX)
        else title
    )
    set_.yugipedia = ExternalIdPair(title, pageid)

    set_.date = _parse_date(
        _strip_markup(get_table_entry(settable, "release_date", "")).strip()
    )
    if set_.contents:
        contents = set_.contents[0]
    else:
        contents = SetContents(formats=[Format.MASTERDUEL])

    found_cards: typing.Set[Card] = set()
    setlists = [
        x for x in data.templates if x.name.strip().lower() == "master duel set list"
    ]
    if not setlists and title in MD_SETS_WITH_UPDATE_LOG:

        @batcher.getPageContents(f"Set Card Lists:{title}")
        def onGetList(raw_list: str):
            rows = "\n".join(
                x.replace("=", "{{=}}")
                for x in get_md_update_log_cards(title, raw_data, raw_list)
            )
            parse_md_set(
                db,
                batcher,
                pageid,
                set_,
                wikitextparser.parse(f"{{{{Master Duel set list|\n{rows}\n}}}}"),
                raw_data,
                settable,
            )

        return True

    if not setlists:
        logging.warn(f"Found Master Duel set without setlists: {title}")
        return False

    raw_imagename = get_table_entry(settable, "image")
    if raw_imagename and raw_imagename.strip():
        raw_imagename = f"File:{raw_imagename.strip()}"
    else:
        raw_imagename = f"File:{title}-Pack-Master Duel.png"

    @batcher.getImageURL(raw_imagename)
    def onGetImage(url: str):
        contents.image = url

    for setlist in setlists:
        for arg in setlist.arguments:
            if not arg.positional:
                continue
            for row in [x.strip() for x in arg.value.split("\n") if x.strip()]:
                # first is card; second is rarity; third is (optional) quantity (in decks) or reprint status (in packs)
                parts = [x.strip() for x in row.split(";") if x.strip()]
                if not parts:
                    continue

                # Drop row options, e.g. "Card (Duel Links) //rarity::[[Common|Normal]]"
                cardname = parts[0].split("//")[0].strip()
                # Replace {{=}} (MediaWiki template for literal "=") with actual "="
                cardname = cardname.replace("{{=}}", "=")
                # Strip any "(Master Duel...)" variant
                cardname = re.sub(r"\s*\(Master Duel[^)]*\)$", "", cardname)
                # Normalize fullwidth angle brackets (e.g. Maliss ＜Q＞) to ASCII
                cardname = cardname.replace("＜", "<").replace("＞", ">")

                def add_card(card: Card):
                    found_cards.add(card)
                    if card not in {p.card for p in contents.cards}:
                        contents.cards.append(CardPrinting(id=uuid.uuid4(), card=card))

                def do(cardname: str):
                    @batcher.getPageID(cardname)
                    def onGetID(cardid: int, _: str):
                        card = db.cards_by_yugipedia_id.get(cardid)
                        if not card:
                            card = db.cards_by_en_name.get(cardname)
                            if not card:
                                card = db.cards_by_normalized_en_name.get(
                                    normalize_card_name(cardname)
                                )
                            if card:
                                add_card(card)
                                return

                            @batcher.getPageID(cardname + " (card)")
                            def onGetID(cardid: int, _: str):
                                card = db.cards_by_yugipedia_id.get(cardid)
                                if not card:
                                    card = db.cards_by_en_name.get(cardname)
                                    if not card:
                                        card = db.cards_by_normalized_en_name.get(
                                            normalize_card_name(cardname)
                                        )
                                if not card:
                                    logging.warn(
                                        f"Unknown card in MD set {title}: {cardname}"
                                    )
                                else:
                                    add_card(card)

                        else:
                            add_card(card)

                do(cardname)
                # Fallback immédiat par nom si la page Yugipedia est manquante
                name_card = find_set_card_by_name(db, cardname)
                if name_card:
                    add_card(name_card)

    def deloldprints():
        for i, printing in enumerate([*contents.cards]):
            if printing.card not in found_cards:
                del contents.cards[i]
                return deloldprints()
                # if printing.card not in {p.card for p in contents.removed_cards}:
                #     contents.removed_cards.append(printing)

    # Some cards are only found by deferred lookups; deleting their printings
    # before those run gave them a new ID every run
    batcher.flushPendingOperations()
    deloldprints()

    if contents not in set_.contents:
        set_.contents.append(contents)

    return True


def parse_dl_set(
    db: Database,
    batcher: "YugipediaBatcher",
    pageid: int,
    set_: Set,
    data: wikitextparser.WikiText,
    raw_data: str,
    settable: wikitextparser.Template,
) -> bool:
    title = batcher.idsToNames[pageid]

    setlists = [x for x in data.templates if x.name.strip().lower() == "set list"]
    if is_rush_duel_dl_set(db, setlists):
        logging.debug(f"Skipping Rush Duel set: {title}")
        if set_.id in db.sets_by_id:
            db._remove_set(set_)
        return False

    set_.name[Language.ENGLISH] = (
        title[: -len(DL_DISAMBIG_SUFFIX)]
        if title.endswith(DL_DISAMBIG_SUFFIX)
        else title
    )
    set_.yugipedia = ExternalIdPair(title, pageid)

    set_.date = _parse_date(
        _strip_markup(get_table_entry(settable, "release_date", "")).strip()
    )
    if set_.contents:
        contents = set_.contents[0]
    else:
        contents = SetContents(formats=[Format.DUELLINKS])

    found_cards: typing.Set[Card] = set()
    if not setlists:
        logging.warn(f"Found Duel Links set without setlists: {title}")
        return False

    raw_imagename = get_table_entry(settable, "image")
    if raw_imagename and raw_imagename.strip():

        @batcher.getImageURL(f"File:{raw_imagename.strip()}")
        def onGetImage(url: str):
            contents.image = url

    for setlist in setlists:
        for arg in setlist.arguments:
            if not arg.positional:
                continue
            for row in [x.strip() for x in arg.value.split("\n") if x.strip()]:
                # 1st is card; 2nd is rarity; 3rd is (optional) reprint status; 4th is (optional) quantity
                parts = [x.strip() for x in row.split(";") if x.strip()]
                if not parts:
                    continue

                cardname = get_dl_row_card_name(parts[0])

                def add_card(card: Card):
                    found_cards.add(card)
                    if card not in {p.card for p in contents.cards}:
                        contents.cards.append(CardPrinting(id=uuid.uuid4(), card=card))

                def do(cardname: str):
                    @batcher.getPageID(cardname)
                    def onGetID(cardid: int, _: str):
                        card = db.cards_by_yugipedia_id.get(cardid)
                        if not card:
                            card = db.cards_by_en_name.get(cardname)
                            if not card:
                                card = db.cards_by_normalized_en_name.get(
                                    normalize_card_name(cardname)
                                )
                            if card:
                                add_card(card)
                                return

                            @batcher.getPageID(cardname + " (card)")
                            def onGetID(cardid: int, _: str):
                                card = db.cards_by_yugipedia_id.get(cardid)
                                if not card:
                                    card = db.cards_by_en_name.get(cardname)
                                    if not card:
                                        card = db.cards_by_normalized_en_name.get(
                                            normalize_card_name(cardname)
                                        )
                                if not card:
                                    logging.warn(
                                        f"Unknown card in DL set {title}: {cardname}"
                                    )
                                else:
                                    add_card(card)

                        else:
                            add_card(card)

                do(cardname)
                # If the Yugipedia page is missing (callback never called), fall back to
                # name lookup. This handles DL sets where the DL-specific page doesn't
                # exist yet but the TCG/OCG card is already in the database.
                name_card = find_set_card_by_name(db, cardname)
                if name_card:
                    add_card(name_card)

    def deloldprints():
        for i, printing in enumerate([*contents.cards]):
            if printing.card not in found_cards:
                del contents.cards[i]
                return deloldprints()
                # if printing.card not in {p.card for p in contents.removed_cards}:
                #     contents.removed_cards.append(printing)

    # Some cards are only found by deferred lookups; deleting their printings
    # before those run gave them a new ID every run
    batcher.flushPendingOperations()
    deloldprints()

    if contents not in set_.contents:
        set_.contents.append(contents)

    return True


def parse_series(
    db: Database,
    batcher: "YugipediaBatcher",
    pageid: int,
    title: str,
    series: Series,
    data: wikitextparser.WikiText,
    seriestable: wikitextparser.Template,
    series_members: typing.Dict[str, typing.Set[Card]],
) -> bool:
    name = title
    if name.endswith(ARCHETYPE_DISAMBIG_SUFFIX):
        name = title[: -len(ARCHETYPE_DISAMBIG_SUFFIX)]
    if name.endswith(SERIES_DISAMBIG_SUFFIX):
        name = title[: -len(SERIES_DISAMBIG_SUFFIX)]

    for locale, key in LOCALES.items():
        value = get_table_entry(seriestable, locale + "_name" if locale else "name")
        if not locale and not value:
            value = name
        if value and value.strip():
            value = _strip_markup(value.strip())
            series.name[Language.normalize(key)] = value

    @batcher.getPageCategories(pageid)
    def onCatsGet(cats: typing.List[int]):
        if batcher.namesToIDs.get(CAT_ARCHETYPES) in cats:
            series.archetype = True
        elif batcher.namesToIDs.get(CAT_SERIES) in cats:
            series.archetype = False

    if name.lower() in series_members:
        series.members.update(series_members[name.lower()])
    if title.lower() in series_members:
        series.members.update(series_members[title.lower()])

    series.yugipedia = ExternalIdPair(title, pageid)
    return True


class Banlist:
    format: str
    date: datetime.date
    cards: typing.Dict[str, Legality]

    def __init__(
        self,
        *,
        format: str,
        date: datetime.date,
        cards: typing.Optional[typing.Dict[str, Legality]] = None,
    ) -> None:
        self.format = format
        self.date = date
        self.cards = cards or {}


BANLIST_STR_TO_LEGALITY = {
    "unlimited": Legality.UNLIMITED,
    "no_longer_on_list": Legality.UNLIMITED,
    "no-longer-on-list": Legality.UNLIMITED,
    "semi-limited": Legality.SEMILIMITED,
    "semi_limited": Legality.SEMILIMITED,
    "limited": Legality.LIMITED,
    "forbidden": Legality.FORBIDDEN,
    "did not exist": Legality.UNRELEASED,
    # speed duel legalities
    "limited_0": Legality.FORBIDDEN,
    "limited_1": Legality.LIMIT1,
    "limited_2": Legality.LIMIT2,
    "limited_3": Legality.LIMIT3,
}


def _parse_banlist(
    batcher: "YugipediaBatcher", pageid: int, format: str, raw_data: str
) -> typing.Optional[Banlist]:
    data = wikitextparser.parse(raw_data)

    limitlists = [
        x for x in data.templates if x.name.strip().lower() == "limitation list"
    ]
    md_limitlists = [
        x
        for x in data.templates
        if x.name.strip().lower() == "master duel limitation status list"
    ]
    if not limitlists and not md_limitlists:
        if (
            format != "masterduel"
        ):  # master duel has a lot of event banlists we want to ignore
            logging.warn(
                f"Found banlist without limitlist template: {batcher.idsToNames[pageid]}"
            )
        return None

    cards: typing.Dict[str, Legality] = {}
    raw_start_date = None

    for limitlist in limitlists:
        raw_start_date = _strip_markup(
            get_table_entry(limitlist, "start_date", "")
        ).strip()

        for arg in limitlist.arguments:
            if arg.name and arg.name.strip().lower() in BANLIST_STR_TO_LEGALITY:
                legality = BANLIST_STR_TO_LEGALITY[arg.name.strip().lower()]
                cardlist = [
                    x.split("//")[0].strip() for x in arg.value.split("\n") if x.strip()
                ]
                for card in cardlist:
                    if card.lower().endswith(DL_DISAMBIG_SUFFIX):
                        card = card[: -len(DL_DISAMBIG_SUFFIX)]
                    cards[card] = legality

    for limitlist in md_limitlists:
        raw_date = get_table_entry(limitlist, "date")
        if raw_date and raw_date.strip():
            raw_start_date = _strip_markup(raw_date).strip()

        for row in [
            x.split("//")[0].strip()
            for x in get_table_entry(limitlist, "cards", "").split("\n")
            if x.strip()
        ]:
            parts = [x.strip() for x in row.split(";")]
            if len(parts) == 2:
                (name, raw_legality) = parts
            elif len(parts) == 3:
                (name, _, raw_legality) = parts
            else:
                logging.warn(
                    f"Unparsable master duel banlist row in {batcher.idsToNames[pageid]}: {row}"
                )
                continue

            if raw_legality.lower() not in BANLIST_STR_TO_LEGALITY:
                logging.warn(
                    f"Unknown legality in master duel banlist row in {batcher.idsToNames[pageid]}: {raw_legality}"
                )
                continue

            cards[name] = BANLIST_STR_TO_LEGALITY[raw_legality.lower()]

    start_date = _parse_date(raw_start_date or "")
    if not start_date:
        logging.warn(
            f"Found invalid start date of {batcher.idsToNames[pageid]}: {raw_start_date}"
        )
        return None

    return Banlist(format=format, date=start_date, cards=cards)


def get_banlist_pages(
    batcher: "YugipediaBatcher",
) -> typing.Dict[str, typing.List[Banlist]]:
    with tqdm.tqdm(
        total=len(BANLIST_CATS), desc="Fetching Yugipedia banlists"
    ) as progress_bar:
        result: typing.Dict[str, typing.List["Banlist"]] = {}

        for format, catname in BANLIST_CATS.items():

            def do(format: str, catname: str):
                @batcher.getCategoryMembers(catname)
                def onGetBanlistCat(members: typing.List[int]):
                    for member in members:

                        def do(member: int):
                            @batcher.getPageID(member)
                            def onGetID(_pageid: int, _title: str):
                                @batcher.getPageContents(member)
                                def onGetContents(raw_data: str):
                                    banlist = _parse_banlist(
                                        batcher, member, format, raw_data
                                    )
                                    if banlist:
                                        result.setdefault(format, [])
                                        result[format].append(banlist)

                        do(member)
                    progress_bar.update(1)

            do(format, catname)

        batcher.flushPendingOperations()
        for format, banlists in result.items():
            banlists.sort(key=lambda b: b.date)
            running_totals: typing.Dict[str, Legality] = {}
            for banlist in banlists:
                for card, legality in {**banlist.cards}.items():
                    if card in running_totals and running_totals[card] == legality:
                        del banlist.cards[card]
                    else:
                        running_totals[card] = legality

        return result


def get_genesys_banlist(
    batcher: "YugipediaBatcher",
) -> typing.Dict[datetime.date, typing.Dict[str, float]]:
    with tqdm.tqdm(total=1, desc="Fetching Yugipedia pointlists") as progress_bar:
        result: typing.Dict[datetime.date, typing.Dict[str, float]] = {}

        # Force cache invalidation for Genesys category to pick up new point lists
        genesys_cat_id = batcher.namesToIDs.get(CAT_BANLIST_GENESYS)
        if genesys_cat_id is not None:
            batcher.categoryMembersCache.pop(genesys_cat_id, None)
        batcher.categoryMembersCache.pop(CAT_BANLIST_GENESYS, None)

        @batcher.getCategoryMembers(CAT_BANLIST_GENESYS)
        def onGetGenesysBanlist(banlists: typing.List[int]):
            for banlist in banlists:

                def do(banlist):
                    @batcher.getPageContents(banlist)
                    def onGetBanlist(raw_data: str):
                        data = wikitextparser.parse(raw_data)

                        tables = [
                            x
                            for x in data.templates
                            if x.name.strip().lower() == "genesys point list"
                        ]
                        if len(tables) != 1:
                            logging.warning(
                                f"Genesys pointlist has odd number of tables: {batcher.idsToNames[banlist]}"
                            )
                            return
                        table = tables[0]

                        date = _parse_date(get_table_entry(table, "date", "").strip())
                        if date is None:
                            logging.warning(
                                f"Genesys pointlist has odd date: {repr(get_table_entry(table, 'date'))}"
                            )
                            return
                        result[date] = {}

                        for raw_card in (
                            get_table_entry(table, "cards", "").strip().split("\n")
                        ):
                            raw_fields = raw_card.strip().split(";")

                            if len(raw_fields) == 0:
                                continue
                            elif len(raw_fields) < 2:
                                logging.warning(
                                    f"Genesys pointlist entry has odd number of fields: '{raw_card.strip()}'"
                                )
                                continue
                            elif len(raw_fields) > 3:
                                logging.warning(
                                    f"Genesys pointlist entry has odd number of fields: '{raw_card.strip()}'"
                                )

                            name = raw_fields[0].strip()
                            # Strip quotes only if wrapping the entire name
                            # e.g. "A Case for K9" -> A Case for K9
                            # But NOT Maxx "C" or Contact "C" (quotes are part of name)
                            if (
                                (name.startswith('"') and name.endswith('"'))
                                or (name.startswith("'") and name.endswith("'"))
                            ) and len(name) > 2:
                                name = name[1:-1].strip()
                            # Also remove any wiki markup link syntax
                            if name.startswith("[[") and name.endswith("]]"):
                                name = name[2:-2]
                            # Handle [[Page|Display]] format
                            if "|" in name and "[[" not in name:
                                pass  # already stripped, keep as-is
                            elif "|" in name:
                                name = name.split("|")[0].strip()
                            points = float(raw_fields[1].strip())

                            result[date][name] = points

                do(banlist)

        batcher.flushPendingOperations()
        # Second flush: getCategoryMembers callback registers getPageContents
        # calls that need another flush to resolve
        batcher.flushPendingOperations()
        progress_bar.update()

        # Verify genesys data was populated
        if len(result) == 0:
            logging.warning(
                "Genesys banlist is EMPTY after parsing! "
                "Category may not have loaded correctly."
            )
        elif len(result) < 5:
            logging.warning(
                f"Genesys banlist only has {len(result)} lists "
                f"(expected at least 5)"
            )

        # Diagnostic logging for Genesys point lists
        total_cards = sum(len(cards) for cards in result.values())
        total_with_points = sum(
            sum(1 for pts in cards.values() if pts > 0) for cards in result.values()
        )
        logging.info(
            f"Genesys pointlists: {len(result)} lists, "
            f"{total_cards} total card entries, "
            f"{total_with_points} with points > 0"
        )
        for date, cards in sorted(result.items()):
            logging.info(f"  Genesys list {date.isoformat()}: {len(cards)} cards")
            # Log a few sample entries for debugging
            sample = list(cards.items())[:3]
            for name, pts in sample:
                logging.info(f"    Sample: '{name}' = {pts}")

        return result


def _smw_ask(query: str) -> typing.Dict[str, typing.Any]:
    n_tries = 0
    while True:
        response = make_request({"action": "ask", "query": query})
        try:
            in_json = response.json()
        except requests.exceptions.JSONDecodeError:
            in_json = {"error": "empty response"}
        if "error" not in in_json and "errors" not in in_json:
            # results is an empty list instead of an empty dict when nothing matches
            return in_json.get("query", {}).get("results") or {}
        n_tries += 1
        if n_tries >= MAX_QUERY_ERROR_RETRIES:
            raise RuntimeError(
                f"Yugipedia SMW query kept returning errors after {MAX_QUERY_ERROR_RETRIES} retries: {json.dumps(in_json.get('error') or in_json.get('errors'))}"
            )
        wait = min(RATE_LIMIT * 30 * (2 ** (n_tries - 1)), 600)
        logging.error(
            f"Yugipedia SMW query returned error: {json.dumps(in_json.get('error') or in_json.get('errors'))}; waiting {wait:.0f}s and retrying (attempt {n_tries}/{MAX_QUERY_ERROR_RETRIES})..."
        )
        time.sleep(wait)


def _smw_raw_date_to_iso(raw: str) -> str:
    # SMW raw dates look like "1/2026/10/31/1/26/31/0" (calendar model/Y/M/D/h/m/s/fraction)
    parts = [int(x) for x in raw.split("/")[1:7]]
    parts += [0] * (6 - len(parts))
    return "%04d-%02d-%02dT%02d:%02d:%02d" % tuple(parts)


def get_card_statuses(
    batcher: "YugipediaBatcher",
) -> typing.Dict[Format, typing.Dict[str, Legality]]:
    result: typing.Dict[Format, typing.Dict[str, Legality]] = {}
    unknown_statuses: typing.Set[str] = set()

    with tqdm.tqdm(
        total=len(CARD_STATUS_PROPERTIES), desc="Fetching Yugipedia card statuses"
    ) as progress_bar:
        for format, prop in CARD_STATUS_PROPERTIES.items():
            statuses = result.setdefault(format, {})
            seen: typing.Set[str] = set()
            cursor: typing.Optional[str] = None

            while True:
                conditions = f"[[{prop}::+]]"
                if cursor:
                    # SMW's ">" is inclusive, so pages sharing the cursor's date are re-fetched; dedup via seen
                    conditions += f"[[Modification date::>{cursor}]]"
                results: typing.Dict[str, typing.Any] = {}
                for offset in range(0, SMW_ASK_LIMIT, SMW_ASK_PAGE):
                    page = _smw_ask(
                        f"{conditions}|?{prop}|?Modification date|sort=Modification date|order=asc|limit={SMW_ASK_PAGE}|offset={offset}"
                    )
                    results.update(page)
                    if len(page) < SMW_ASK_PAGE:
                        break

                n_new = 0
                last_date = cursor
                for title, info in results.items():
                    printouts = info.get("printouts", {})
                    dates = printouts.get("Modification date") or []
                    if dates and dates[0].get("raw"):
                        last_date = _smw_raw_date_to_iso(dates[0]["raw"])
                    if title in seen:
                        continue
                    seen.add(title)
                    n_new += 1

                    values = printouts.get(prop) or []
                    if not values:
                        continue
                    raw_status = values[0].get("fulltext", "").strip().lower()
                    if raw_status in CARD_STATUS_TO_LEGALITY:
                        statuses[title] = CARD_STATUS_TO_LEGALITY[raw_status]
                    elif raw_status not in CARD_STATUSES_IGNORED:
                        unknown_statuses.add(raw_status)

                if len(results) < SMW_ASK_LIMIT or n_new == 0:
                    break
                if last_date == cursor:
                    logging.warn(
                        f"More than {SMW_ASK_LIMIT} pages share modification date {cursor}; some {prop} values may be missing"
                    )
                    break
                cursor = last_date

            logging.info(f"Found {len(statuses)} cards with a {prop}")
            progress_bar.update(1)

    for raw_status in unknown_statuses:
        logging.warn(f"Found unknown card status on Yugipedia: {raw_status}")

    return result


def apply_card_statuses(
    db: Database,
    batcher: "YugipediaBatcher",
    card_statuses: typing.Dict[Format, typing.Dict[str, Legality]],
) -> None:
    cards_by_page_name: typing.Dict[str, Card] = {}
    for card in db.cards:
        for page in card.yugipedia_pages or []:
            if page.name:
                cards_by_page_name.setdefault(page.name, card)

    # Match by page ID first: stored page names go stale when Yugipedia pages get renamed
    # (e.g. "Enhanced Metalmorph" -> "Max Metalmorph"), and SMW only gives us current titles
    title_to_id: typing.Dict[str, int] = {}
    for title in {t for statuses in card_statuses.values() for t in statuses}:

        def do(title: str):
            @batcher.getPageID(title)
            def onGetID(pageid: int, _title: str):
                title_to_id[title] = pageid

        do(title)
    batcher.flushPendingOperations()

    touched: typing.Set[Card] = set()
    for format, statuses in card_statuses.items():
        for title, legality in statuses.items():
            card = None
            if title in title_to_id:
                card = db.cards_by_yugipedia_id.get(title_to_id[title])
            if card is None:
                card = cards_by_page_name.get(title)
            if card is None or card.illegal:
                continue

            if format in card.legality:
                card.legality[format].legality = legality
            else:
                card.legality[format] = CardLegality(legality=legality)
            touched.add(card)

    # parse_card only creates Genesys data for cards with a TCG legality or Genesys points;
    # cards that just got their TCG legality here deserve the same default
    for card in touched:
        tcg = card.legality.get(Format.TCG)
        if (
            Format.GENESYS not in card.legality
            and tcg
            and tcg.legality is not Legality.UNKNOWN
            and tcg.legality is not Legality.UNRELEASED
        ):
            card.legality[Format.GENESYS] = CardLegality(points=0)

    logging.info(f"Applied Yugipedia TCG/OCG statuses to {len(touched)} cards")


_ORDINALS = [
    "1st",
    "2nd",
    "3rd",
    "4th",
    "5th",
    "6th",
    "7th",
    "8th",
    "9th",
    "10th",
    "11th",
    "12th",
    "13th",
    "14th",
    "15th",
    "16th",
    "17th",
    "18th",
    "19th",
    "20th",
]


def build_alternate_artworks_from_images(db: "Database") -> None:
    """Populate alternateArtworks from card.images for cards with 2+ art treatments.

    Uses the artwork URLs already resolved from the cardtable (same source as the
    thumbnails shown on each card's Yugipedia page), so no extra API calls are needed.
    """
    for card in db.cards:
        if len(card.images) < 2:
            card.alternate_artworks = []
            continue
        entries: typing.List[typing.Dict[str, str]] = []
        for i, img in enumerate(card.images):
            label = _ORDINALS[i] if i < len(_ORDINALS) else f"{i + 1}th"
            entry: typing.Dict[str, str] = {"label": label}
            if img.crop_art:
                entry["artworkUrl"] = img.crop_art
            if img.card_art:
                entry["cardUrl"] = img.card_art
            if "artworkUrl" in entry or "cardUrl" in entry:
                entries.append(entry)
        card.alternate_artworks = entries if len(entries) >= 2 else []


def import_from_yugipedia(
    db: Database,
    *,
    import_cards: bool = True,
    import_sets: bool = True,
    import_series: bool = True,
    production: bool = False,
    partition_filepath: typing.Optional[str] = None,
    specific_pages: typing.Sequence[typing.Union[int, str]] = (),
) -> typing.Tuple[int, int]:
    n_found = n_new = 0

    check_export_format()

    with YugipediaBatcher() as batcher:
        atexit.register(
            lambda: batcher.saveCachesToDisk()
        )  # to ensure we never lose cache data

        series_members: typing.Dict[str, typing.Set[Card]] = {}

        if partition_filepath is None:
            # process everything we can get our grubby mitts on
            cards, sets, series, skills = _get_lists(
                db,
                batcher,
                import_cards=import_cards,
                import_sets=import_sets,
                import_series=import_series,
                production=production,
            )
        else:
            # only process what's given in the spec file
            with open(partition_filepath, encoding="utf-8") as file:
                things: typing.Dict[str, typing.List[int]] = json.load(file)
                cards = things.get("cards", [])
                sets = things.get("sets", [])
                series = things.get("series", [])
                skills = things.get("skills", [])

            # if we don't process every card before we process every series,
            # the series table will be all messed up. Fix that via DB lookup.
            for existing_series in db.series:
                if existing_series.yugipedia:
                    name = existing_series.yugipedia.name.lower()
                    series_members.setdefault(name, set())
                    for member in existing_series.members:
                        series_members[name].add(member)

        if partition_filepath is None and import_sets and not specific_pages:
            report_uncovered_sets(batcher, sets)

        if len(specific_pages) > 0:
            specific_ids: typing.List[int] = []
            for page in specific_pages:

                def get_page_id(page: typing.Union[int, str]):
                    @batcher.getPageID(page)
                    def on_get_id(id: int, title: str):
                        specific_ids.append(id)

                get_page_id(page)
            batcher.flushPendingOperations()
            cards = [x for x in cards if x in specific_ids]
            sets = [x for x in sets if x in specific_ids]
            series = [x for x in series if x in specific_ids]

        if import_cards:
            banlists = get_banlist_pages(batcher)
            genesys_banlist = get_genesys_banlist(batcher)
            errata_titles = get_errata_pages(batcher)

            for pageid in tqdm.tqdm(cards, desc="Importing cards from Yugipedia"):

                def do(pageid: int):
                    @batcher.getPageCategories(pageid)
                    def onGetCats(categories: typing.List[int]):
                        @batcher.getPageContents(pageid)
                        def onGetData(raw_data: str):
                            nonlocal n_found, n_new

                            data = wikitextparser.parse(raw_data)
                            try:
                                cardtable = next(
                                    iter(
                                        [
                                            x
                                            for x in data.templates
                                            if x.name.strip().lower() == "cardtable2"
                                        ]
                                    )
                                )
                            except StopIteration:
                                logging.warn(
                                    f"Found card without card table: {batcher.idsToNames[pageid]}"
                                )
                                return

                            ct = (
                                get_table_entry(cardtable, "card_type", "monster")
                                .strip()
                                .lower()
                            )
                            if (
                                "counter" in ct
                                or batcher.namesToIDs.get(CAT_TOKENS) in categories
                            ):
                                ct = "token"
                            if batcher.namesToIDs.get(CAT_SKILLS) in categories:
                                ct = "skill"
                            if ct not in CardType._value2member_map_:
                                logging.warn(f"Found card with illegal card type: {ct}")
                                return

                            found = pageid in db.cards_by_yugipedia_id
                            card = db.cards_by_yugipedia_id.get(pageid)
                            if not card:
                                value = get_table_entry(cardtable, "database_id", "")
                                vmatch = re.match(r"^\d+", value.strip())
                                value = get_table_entry(cardtable, "password", "")
                                vmatch = re.match(r"^\d+", value.strip())
                                if vmatch:
                                    card = db.cards_by_password.get(vmatch.group(0))
                            if not card:
                                value = get_table_entry(cardtable, "database_id", "")
                                vmatch = re.match(r"^\d+", value.strip())
                                if vmatch:
                                    card = db.cards_by_konami_cid.get(int(vmatch[0]))

                            if not card:
                                # This loop was problematic if card was None.
                                # Replaced with a more robust check for existing card by name.
                                # The original logic for finding by name was:
                                # if not card and batcher.idsToNames[pageid] != "Token":
                                #     card = db.cards_by_en_name.get(batcher.idsToNames[pageid])
                                # This is now handled by the `db.cards_by_en_name.get` call below.
                                pass

                            if not card:
                                # find by english name except for Token, which has a lot of cards called exactly that
                                if batcher.idsToNames[pageid] != "Token":
                                    # Try exact name first
                                    card = db.cards_by_en_name.get(
                                        batcher.idsToNames[pageid]
                                    )

                                    # If not found, try normalized name (for similar names with different special chars)
                                    if not card:
                                        normalized_name = normalize_card_name(
                                            batcher.idsToNames[pageid]
                                        )
                                        if normalized_name:
                                            card = db.cards_by_normalized_en_name.get(
                                                normalized_name
                                            )
                                            if card:
                                                logging.info(
                                                    f"Found card by normalized name: '{batcher.idsToNames[pageid]}' "
                                                    f"matched existing card '{card.text[Language.ENGLISH].name}'"
                                                )

                            if not card:
                                # new card!
                                n_new += 1
                                card = Card(
                                    id=uuid.uuid4(),
                                    text={},
                                    card_type=CardType(ct),
                                )

                            if parse_card(
                                batcher,
                                pageid,
                                card,
                                data,
                                categories,
                                banlists,
                                series_members,
                                genesys_banlist,
                                errata_titles,
                            ):
                                n_found += 1  # This was `db.add_card(card)` and then `if found: n_found += 1 else: n_new += 1`.
                                # The new logic increments n_new when card is created, so n_found is for updates.
                                db.add_card(card)

                do(pageid)
                # progress_bar.update(1) removed because tqdm iterator handles it

            skill_release_dates = get_skill_release_dates() if skills else None

            for pageid in tqdm.tqdm(skills, desc="Importing skills from Yugipedia"):

                def do_skill(pageid: int):
                    @batcher.getPageContents(pageid)
                    def onGetData(raw_data: str):
                        nonlocal n_found, n_new
                        data = wikitextparser.parse(raw_data)

                        # Check if card exists (by Yugipedia ID or Name)
                        # Skills might share name with cards (like "Destiny Draw"), so ID check is primary.
                        # But separated lists mean we might have collision in "cards_by_en_name" if we mix them?
                        # db.cards_by_en_name maps to a single Card.
                        # If a skill has same name as card, one overwrites other in that map.
                        # We should rely on ID.

                        found = pageid in db.cards_by_yugipedia_id
                        card = db.cards_by_yugipedia_id.get(pageid)

                        if not card:
                            # Try looking up by name?
                            # For skills, maybe less critical to link to existing if we are building fresh.
                            # But if we download existing DB, we want to update.
                            # Use batcher.idsToNames[pageid] for the name.
                            card = db.cards_by_en_name.get(batcher.idsToNames[pageid])

                            # If not found, try normalized name
                            if not card:
                                normalized_name = normalize_card_name(
                                    batcher.idsToNames[pageid]
                                )
                                if normalized_name:
                                    card = db.cards_by_normalized_en_name.get(
                                        normalized_name
                                    )
                                    if card:
                                        logging.info(
                                            f"Found skill by normalized name: '{batcher.idsToNames[pageid]}' "
                                            f"matched existing skill '{card.text[Language.ENGLISH].name}'"
                                        )

                        if not card:
                            n_new += 1
                            card = Card(
                                id=uuid.uuid4(),
                                text={},
                                card_type=CardType.SKILL,
                            )

                        if parse_skill(
                            batcher, pageid, card, data, skill_release_dates
                        ):
                            n_found += 1
                            # Associate Yugipedia ID
                            # db.add_card sets cards_by_yugipedia_id but we need to set it on card object first?
                            # No, db.add_card uses card.yugipedia_pages if present.
                            # We need to add ExternalIdPair.

                            if not card.yugipedia_pages:
                                card.yugipedia_pages = []

                            # Check if this page ID is already in
                            if not any(x.id == pageid for x in card.yugipedia_pages):
                                # We need the name. batcher.idsToNames[pageid] should have it.
                                title = batcher.idsToNames.get(pageid, "Unknown")
                                card.yugipedia_pages.append(
                                    ExternalIdPair(title, pageid)
                                )

                            db.add_card(card)

                do_skill(pageid)
                # progress_bar.update(1) removed because tqdm iterator handles it

            batcher.saveCachesToDisk()

        if import_cards:
            # Flush remaining callbacks so all card.images URLs are resolved
            # before building alternateArtworks from them.
            batcher.flushPendingOperations()
            build_alternate_artworks_from_images(db)
            batcher.saveCachesToDisk()

            # Applied to every card, not just the ones parsed this run: in incremental runs,
            # cards whose page didn't change still need their current status refreshed.
            # Partition runs only warm the page cache, so they skip this.
            if partition_filepath is None:
                apply_card_statuses(db, batcher, get_card_statuses(batcher))

        if import_sets:
            extended_art_cards = get_extended_art_cards(batcher)

            for setid in tqdm.tqdm(sets, desc="Importing sets from Yugipedia"):

                def do(pageid: int):
                    @batcher.getPageContents(pageid)
                    def onGetData(raw_data: str):
                        nonlocal n_found, n_new, cards

                        data = wikitextparser.parse(raw_data)

                        settables = [
                            x
                            for x in data.templates
                            if x.name.strip().lower() == "infobox set"
                        ]
                        for settable in settables:

                            def do(settable: wikitextparser.Template):
                                nonlocal cards

                                found = True
                                set_ = db.sets_by_yugipedia_id.get(pageid)
                                if not set_:
                                    for arg in settable.arguments:
                                        if arg.name and arg.name.strip().endswith(
                                            DBID_SUFFIX
                                        ):
                                            db_ids = [
                                                x.strip()
                                                for x in arg.value.replace(
                                                    "*", ""
                                                ).split("\n")
                                                if x.strip()
                                            ]
                                            try:
                                                for db_id in db_ids:
                                                    candidate = (
                                                        db.sets_by_konami_sid.get(
                                                            int(db_id)
                                                        )
                                                    )
                                                    # Only reuse if the candidate has
                                                    # no Yugipedia ID yet, or it already
                                                    # points to this exact page. This
                                                    # prevents two distinct Yugipedia
                                                    # pages (e.g. a main set and its
                                                    # +1 Bonus Pack) from sharing the
                                                    # same DB entry via a common Konami
                                                    # locale SID.
                                                    if candidate and (
                                                        not candidate.yugipedia
                                                        or candidate.yugipedia.id
                                                        == pageid
                                                    ):
                                                        set_ = candidate
                                                        break
                                            except ValueError:
                                                if arg.value.strip() != "none":
                                                    logging.warn(
                                                        f'Unparsable konami set ID for {arg.name} in {batcher.idsToNames.get(pageid, pageid)}: "{arg.value}"'
                                                    )
                                if not set_:
                                    en_name_candidate = db.sets_by_en_name.get(
                                        get_table_entry(settable, "en_name", "")
                                    )
                                    if en_name_candidate and (
                                        not en_name_candidate.yugipedia
                                        or en_name_candidate.yugipedia.id == pageid
                                    ):
                                        set_ = en_name_candidate
                                if not set_:
                                    set_ = Set(id=uuid.uuid4())
                                    found = False

                                cards = cards or [*get_card_pages(batcher)]

                                @batcher.getPageID(pageid)
                                def onGetID(pageid: int, title: str):
                                    nonlocal n_found, n_new

                                    if parse_tcg_ocg_set(
                                        db,
                                        batcher,
                                        pageid,
                                        set_,
                                        data,
                                        raw_data,
                                        settable,
                                        extended_art_cards,
                                    ):
                                        db.add_set(set_)
                                        if found:
                                            n_found += 1
                                        else:
                                            n_new += 1

                            do(settable)

                        md_settables = [
                            x
                            for x in data.templates
                            if x.name.strip().lower() == "infobox master duel set"
                        ]
                        for md_settable in md_settables:

                            @batcher.getPageID(pageid)
                            def onGetName(pageid: int, title: str):
                                found = True
                                set_ = db.sets_by_yugipedia_id.get(pageid)
                                if not set_:
                                    set_ = Set(id=uuid.uuid4())
                                    found = False

                                if parse_md_set(
                                    db,
                                    batcher,
                                    pageid,
                                    set_,
                                    data,
                                    raw_data,
                                    md_settable,
                                ):
                                    nonlocal n_found, n_new
                                    db.add_set(set_)
                                    if found:
                                        n_found += 1
                                    else:
                                        n_new += 1

                        dl_settables = [
                            x
                            for x in data.templates
                            if x.name.strip().lower() == "infobox duel links set"
                        ]
                        for dl_settable in dl_settables:

                            @batcher.getPageID(pageid)
                            def onGetName(pageid: int, title: str):
                                found = True
                                set_ = db.sets_by_yugipedia_id.get(pageid)
                                if not set_:
                                    set_ = Set(id=uuid.uuid4())
                                    found = False

                                if parse_dl_set(
                                    db,
                                    batcher,
                                    pageid,
                                    set_,
                                    data,
                                    raw_data,
                                    dl_settable,
                                ):
                                    nonlocal n_found, n_new
                                    db.add_set(set_)
                                    if found:
                                        n_found += 1
                                    else:
                                        n_new += 1

                        if not settables and not md_settables and not dl_settables:

                            @batcher.getPageID(pageid)
                            def onGetName(pageid: int, title: str):
                                logging.warn(f"Found set without set table: {title}")

                            return

                do(setid)

            batcher.saveCachesToDisk()

        if import_series:
            for seriesid in tqdm.tqdm(series, desc="Importing series from Yugipedia"):

                def do(pageid: int):
                    @batcher.getPageContents(pageid)
                    def onGetData(raw_data: str):
                        nonlocal n_found, n_new

                        title = batcher.idsToNames.get(pageid)
                        if title is None:
                            logging.warning(f"Found series ID without title: {pageid}")
                            return
                        if (
                            f"[[{CAT_RUSH_DUEL_SERIES}]]" in raw_data
                            and "[[Category:TCG and OCG archetypes]]" not in raw_data
                            and "[[Category:TCG and OCG series]]" not in raw_data
                        ):
                            logging.debug(f"Skipping Rush Duel series: {title}")
                            return
                        data = wikitextparser.parse(raw_data)

                        seriestables = [
                            x
                            for x in data.templates
                            if x.name.strip().lower()
                            in {
                                "infobox archseries",
                                "infobox archetype",
                                "infobox series",
                            }
                        ]
                        for seriestable in seriestables:
                            series = db.series_by_yugipedia_id.get(pageid)
                            found = True
                            if not series and title.endswith(ARCHETYPE_DISAMBIG_SUFFIX):
                                series = db.series_by_en_name.get(
                                    title[: -len(ARCHETYPE_DISAMBIG_SUFFIX)]
                                )
                            if not series and title.endswith(SERIES_DISAMBIG_SUFFIX):
                                series = db.series_by_en_name.get(
                                    title[: -len(SERIES_DISAMBIG_SUFFIX)]
                                )
                            if not series:
                                series = db.series_by_en_name.get(title)
                            if not series:
                                series = Series(id=uuid.uuid4())
                                found = False

                            # Deduplication Logic
                            if str(series.id) in BAD_TO_GOOD_SERIES_UUIDS:
                                keeper_uuid_str = BAD_TO_GOOD_SERIES_UUIDS[
                                    str(series.id)
                                ]
                                keeper_uuid = uuid.UUID(keeper_uuid_str)

                                if keeper_uuid in db.series_by_id:
                                    series = db.series_by_id[keeper_uuid]
                                    found = True
                                    logging.info(
                                        f"Deduplicating series '{title}': Merging into Keeper {keeper_uuid}"
                                    )
                                else:
                                    series = Series(id=keeper_uuid)
                                    found = False
                                    logging.info(
                                        f"Deduplicating series '{title}': Creating Keeper {keeper_uuid}"
                                    )

                            if parse_series(
                                db,
                                batcher,
                                pageid,
                                title,
                                series,
                                data,
                                seriestable,
                                series_members,
                            ):
                                db.add_series(series)
                                if found:
                                    n_found += 1
                                else:
                                    n_new += 1

                        if not seriestables:
                            logging.warn(
                                f"Found series without series table: {batcher.idsToNames[pageid]}"
                            )
                            return

                do(seriesid)

        # events link to cards and Skills, so they go last; partitions leave them to the final run
        if import_cards and partition_filepath is None:
            batcher.flushPendingOperations()
            event_titles = {
                pageid: title
                for pageid, title in _get_category_page_titles(
                    batcher, CAT_DL_EVENTS
                ).items()
                if title not in NOT_DL_EVENTS and not NOT_DL_EVENTS_PATTERN.match(title)
            }
            character_pages = {
                _normalize_smw_title(x)
                for x in _get_category_page_titles(batcher, CAT_DL_CHARACTERS).values()
            }
            dl_card_pages = {
                _normalize_smw_title(x)
                for x in _get_category_page_titles(batcher, CAT_DL_CARDS).values()
            }

            # Duel Links only cards come first, so events can link to them
            dl_only_titles = {
                pageid: title
                for pageid, title in _get_category_page_titles(
                    batcher, CAT_VG_NO_COUNTERPART
                ).items()
                if _normalize_smw_title(title) in dl_card_pages
            }
            rush_titles = {
                _normalize_smw_title(x)
                for x in _get_category_page_titles(batcher, CAT_RUSH_CARDS).values()
            }
            dl_rush_pages: typing.Set[str] = set()
            dl_only_ids: typing.Set[uuid.UUID] = set()
            dl_only_outcomes: typing.Dict[str, int] = {}
            for pageid, title in tqdm.tqdm(
                dl_only_titles.items(), desc="Importing Duel Links only cards"
            ):
                if specific_pages and pageid not in specific_ids:
                    continue

                def do_dl_only_card(pageid: int, title: str):
                    @batcher.getPageContents(pageid)
                    def onGetData(raw_data: str):
                        outcome, card = parse_dl_only_card(
                            db, batcher, pageid, title, raw_data, rush_titles
                        )
                        dl_only_outcomes[outcome] = dl_only_outcomes.get(outcome, 0) + 1
                        if outcome == "rush":
                            dl_rush_pages.add(_normalize_smw_title(title))
                        elif outcome == "card" and card:
                            db.add_card(card)
                            dl_only_ids.add(card.id)

                do_dl_only_card(pageid, title)

            batcher.flushPendingOperations()
            logging.info(f"Duel Links only cards: {dl_only_outcomes}")
            # an empty category means it couldn't be read, not that every card is gone
            if not specific_pages and dl_only_titles:
                for card in [x for x in db.cards if x.duel_links_only]:
                    if card.id not in dl_only_ids:
                        logging.info(
                            f"Removing Duel Links only card: {card.text[Language.ENGLISH].name}"
                        )
                        db._remove_card(card)

            event_type_runs = get_event_type_runs()
            events = [*event_titles]
            if specific_pages:
                events = [x for x in events if x in specific_ids]

            for pageid in tqdm.tqdm(events, desc="Importing events from Yugipedia"):

                def do_event(pageid: int):
                    @batcher.getPageContents(pageid)
                    def onGetData(raw_data: str):
                        nonlocal n_found, n_new
                        title = event_titles.get(pageid) or batcher.idsToNames.get(
                            pageid, ""
                        )
                        event = db.events_by_yugipedia_id.get(
                            pageid
                        ) or db.events_by_yugipedia_name.get(title)
                        found = event is not None
                        if event is None:
                            event = Event(id=uuid.uuid4())
                        if parse_event(
                            db,
                            batcher,
                            pageid,
                            title,
                            event,
                            raw_data,
                            character_pages,
                            dl_card_pages,
                            dl_rush_pages,
                            event_type_runs,
                        ):
                            db.add_event(event)
                            if found:
                                n_found += 1
                            else:
                                n_new += 1
                            if not any(run.start_date for run in event.runs):
                                logging.warning(
                                    f"Duel Links event without dates: {title}"
                                )

                do_event(pageid)

            batcher.flushPendingOperations()
            canonicalize_skill_archetypes(db)
            link_skills_to_events(db)
            link_cards_to_events(db)
            report_event_run_coverage(db)
            # an empty list means the category couldn't be read, not that every event is gone
            if not specific_pages and events:
                still_there = set(events)
                for event in [*db.events]:
                    if not event.yugipedia or event.yugipedia.id not in still_there:
                        db.remove_event(event)
            batcher.saveCachesToDisk()

    # after the batcher has flushed every import; only a full run knows every page that still exists
    if partition_filepath is None and not specific_pages:
        remove_deleted_pages(
            db,
            [*cards, *sets, *series, *skills],
            check_cards=import_cards,
            check_sets=import_sets,
        )

    report_skipped_set_list_rows()
    return n_found, n_new


def _get_lists(
    db: Database,
    batcher: "YugipediaBatcher",
    *,
    import_cards: bool = True,
    import_sets: bool = True,
    import_series: bool = True,
    production: bool = False,
) -> typing.Tuple[
    typing.List[int], typing.List[int], typing.List[int], typing.List[int]
]:
    """Returns (cardIDs, setIDs, seriesIDs, skillIDs)."""

    last_access = db.last_yugipedia_read
    # Prefer the temp-cached timestamp if it is more recent than the DB value.
    # This guards against clearCache() being triggered when aggregate.zip on the
    # release server is stale (e.g. upstream repo not updated in 30+ days).
    cached_ts = getattr(batcher, "cachedLastYugipediaRead", None)
    if cached_ts is not None and (last_access is None or cached_ts > last_access):
        last_access = cached_ts

    db.last_yugipedia_read = (
        datetime.datetime.now()
    )  # a conservative estimate of when we accessed, so we don't miss new changelog entries
    batcher.cachedLastYugipediaRead = db.last_yugipedia_read

    if last_access is not None:
        if (
            production
            and datetime.datetime.now().timestamp() - last_access.timestamp()
            > TIME_TO_JUST_REDOWNLOAD_ALL_PAGES
        ):
            # fetching the changelog would take too long; just blow up the cache
            batcher.clearCache()
        else:
            # We add a safety margin (48h) to ensure we overlap with the previous run (24h)
            # This handles cases where the previous run might have missed something, if we are slightly delayed,
            # or if a build was skipped entirely (covers up to 2 missed builds).
            margin = datetime.timedelta(hours=48)
            effective_last_access = last_access - margin

            # clear the cache of any changed pages since (last_access - margin)
            _ = [*get_changelog(batcher, effective_last_access)]
            # also clear the cache of the main categories, so we don't miss new cards/sets
            batcher.removeFromCache(CAT_TCG_CARDS)
            batcher.removeFromCache(CAT_OCG_CARDS)
            for _set_cat in SET_CATS:
                batcher.removeFromCache(_set_cat)
            # Clear ALL category-member caches so that pages newly added to any
            # subcategory of SET_CATS (e.g. a freshly created +1 Expansion Pack)
            # are not silently skipped due to stale sub-category member lists.
            batcher.categoryMembersCache.clear()

    # Invalidate cache for all cards with alternate artworks so their cardtable
    # is re-fetched from Yugipedia this run — ensures new artworks and missing
    # crop_art entries are picked up even for cards already known to YGOProDeck.
    if import_cards:

        @batcher.getCategoryMembers("Category:OCG/TCG cards with alternate artworks")
        def _invalidate_alt_artwork_cards(member_ids: typing.List[int]):
            for page_id in member_ids:
                batcher.removeFromCache(page_id)

        batcher.flushPendingOperations()

    cards = []
    if import_cards:
        cards = [*get_card_pages(batcher)]
        for _id in cards:
            batcher.missingPagesCache.discard(str(_id))

    sets = []
    if import_sets:
        sets = [*get_set_pages(batcher)]
        for _id in sets:
            batcher.missingPagesCache.discard(str(_id))

    series = []
    if import_series:
        series = [*get_series_pages(batcher)]
        for _id in series:
            batcher.missingPagesCache.discard(str(_id))

    skills = []
    if import_cards:
        # We also treat skills as cards during import phase usually, but here we want separation
        skills = [*get_skill_pages(batcher)]
        for _id in skills:
            batcher.missingPagesCache.discard(str(_id))

    if cards and skills:
        # Filter out any skills that were accidentally picked up as cards (e.g. from TCG categories)
        skills_set = set(skills)
        cards = [c for c in cards if c not in skills_set]

    return (cards, sets, series, skills)


def generate_yugipedia_partitions(
    db: Database,
    file_prefix: str,
    n_parts: int,
    *,
    import_cards: bool = True,
    import_sets: bool = True,
    import_series: bool = True,
    production: bool = False,
) -> int:
    """Generates ``n_parts`` partition files, each with the prefix of ``file_prefix``.
    For example, a prefix of "folder/file" would write to files "folder/file1.json", "folder/file2.json", etc.
    Returns the number of cards, sets, and series found.
    """

    with YugipediaBatcher() as batcher:
        cards, sets, series, skills = _get_lists(
            db,
            batcher,
            import_cards=import_cards,
            import_sets=import_sets,
            import_series=import_series,
            production=production,
        )

    unwrapped = [
        *(("card", x) for x in cards),
        *(("set", x) for x in sets),
        *(("series", x) for x in series),
        *(("skill", x) for x in skills),
    ]
    random.shuffle(unwrapped)
    n_things = len(unwrapped)
    chunk_size = math.ceil(n_things / n_parts)

    for i in range(1, n_parts + 1):
        things = unwrapped[0:chunk_size]
        del unwrapped[0:chunk_size]

        part_cards = [x[1] for x in things if x[0] == "card"]
        part_sets = [x[1] for x in things if x[0] == "set"]
        part_series = [x[1] for x in things if x[0] == "series"]
        part_skills = [x[1] for x in things if x[0] == "skill"]

        with open(f"{file_prefix}{i}.json", "w", encoding="utf-8") as file:
            json.dump(
                {
                    "cards": part_cards,
                    "sets": part_sets,
                    "series": part_series,
                    "skills": part_skills,
                },
                file,
            )

    return n_things


BATCH_MAX = 50

PAGES_FILENAME = "yugipedia_pages.json"
CONTENTS_FILENAME = "yugipedia_contents.json"
KNOWN_EXPORT_NAMESPACE = "http://www.mediawiki.org/xml/export-0.11/"
"""The XML export schema Yugipedia was last seen using. Parsing does not depend on it;
a different one only raises a warning, so we notice MediaWiki upgrades."""
EXPORT_CANARY_PAGE = "Dark Magician"
"""A page that always exists and has a card table, fetched at startup to check we can still read exports."""

_warned_export_namespaces: typing.Set[str] = set()


class YugipediaExportError(RuntimeError):
    """Yugipedia's XML export can no longer be read. Raised instead of marking every page as missing."""


def _ci_annotation(level: str, title: str, message: str):
    """Logs a message, also shown on the GitHub Actions run summary when running there."""
    getattr(logging, {"notice": "info"}.get(level, level))(f"{title}: {message}")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level} title={title}::{message}", flush=True)


def _local_name(element: xml.etree.ElementTree.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _child(
    element: xml.etree.ElementTree.Element, name: str
) -> typing.Optional[xml.etree.ElementTree.Element]:
    return next((x for x in element if _local_name(x) == name), None)


def parse_export(response_text: str) -> typing.List[typing.Tuple[int, str, str]]:
    """Parses a ``Special:Export``-style response into (page ID, title, wikitext) tuples.
    Works whatever the export schema version is; raises :class:`YugipediaExportError` if the structure changed.
    """
    try:
        root = xml.etree.ElementTree.fromstring(response_text)
    except xml.etree.ElementTree.ParseError as e:
        raise YugipediaExportError(
            f"Yugipedia export is not valid XML ({e}): {response_text[:200]!r}"
        )
    if _local_name(root) != "mediawiki":
        raise YugipediaExportError(
            f"Unexpected Yugipedia export root element: {root.tag}"
        )

    namespace = root.tag[1:].split("}", 1)[0] if root.tag.startswith("{") else ""
    if (
        namespace != KNOWN_EXPORT_NAMESPACE
        and namespace not in _warned_export_namespaces
    ):
        _warned_export_namespaces.add(namespace)
        _ci_annotation(
            "warning",
            "Yugipedia export format changed",
            f"XML export namespace is now '{namespace}' (was '{KNOWN_EXPORT_NAMESPACE}'). "
            "Pages are still read; check the data, then update KNOWN_EXPORT_NAMESPACE.",
        )

    result: typing.List[typing.Tuple[int, str, str]] = []
    for page_xml in root:
        if _local_name(page_xml) != "page":
            continue
        id_xml = _child(page_xml, "id")
        title_xml = _child(page_xml, "title")
        revision_xml = _child(page_xml, "revision")
        text_xml = _child(revision_xml, "text") if revision_xml is not None else None
        if id_xml is None or title_xml is None or text_xml is None:
            raise YugipediaExportError(
                f"Yugipedia export page without id/title/revision/text: "
                f"{xml.etree.ElementTree.tostring(page_xml)[:300]!r}"
            )
        result.append(
            (int(id_xml.text or ""), title_xml.text or "", text_xml.text or "")
        )
    return result


def check_export_format():
    """Fetches a page that always exists and fails loudly if its contents cannot be read back."""
    pages = parse_export(
        make_request(
            {
                "action": "query",
                "export": 1,
                "exportnowrap": 1,
                "titles": EXPORT_CANARY_PAGE,
            }
        ).text
    )
    if not any(
        title == EXPORT_CANARY_PAGE and "cardtable2" in contents.lower()
        for _, title, contents in pages
    ):
        _ci_annotation(
            "error",
            "Yugipedia export unreadable",
            f"Could not read the card table of '{EXPORT_CANARY_PAGE}' from the XML export; aborting before pages get marked as missing.",
        )
        raise YugipediaExportError(
            f"Could not read '{EXPORT_CANARY_PAGE}' from the Yugipedia XML export"
        )


IMAGE_URLS_FILENAME = "yugipedia_images.json"
CAT_MEMBERS_FILENAME = "yugipedia_members.json"
PAGE_CATS_FILENAME = "yugipedia_categories.json"
MISSING_PAGES_FILENAME = "yugipedia_missing.json"
LAST_READ_FILENAME = "yugipedia_last_read.json"

CACHE_VERSION = 3
"""Bump this to make the next run forget the pages cached as missing and the cached set card galleries.
2: Yugipedia moved to the export-0.11 XML schema (Oct 2026); every page fetched since was wrongly marked missing.
3: The changelog didn't cover set card galleries, so the cached ones never got the images added to them since.
"""


class CategoryMemberType(enum.Enum):
    PAGE = "page"
    SUBCAT = "subcat"
    FILE = "file"


class CategoryMember(WikiPage):
    def __init__(self, id: int, name: str, type: CategoryMemberType) -> None:
        super().__init__(id, name)
        self.type = type


class YugipediaBatcher:
    use_cache: bool
    missingPagesCache: typing.Set[str]

    def __init__(self) -> None:
        self.namesToIDs = {}
        self.idsToNames = {}
        self.use_cache = True
        self.missingPagesCache = set()

        self.pendingGetPageContents = {}
        self.pageContentsCache = {}

        self.pendingGetPageCategories = {}
        self.pageCategoriesCache = {}

        self.imagesCache = {}
        self.pendingImages = {}

        self.categoryMembersCache = {}
        self.videoGameTitles = {}

        self.pendingGetPageID = {}

        path = os.path.join(TEMP_DIR, PAGES_FILENAME)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as file:
                pages = json.load(file)
                self.namesToIDs = {page["name"]: page["id"] for page in pages}
                self.idsToNames = {page["id"]: page["name"] for page in pages}

        path = os.path.join(TEMP_DIR, MISSING_PAGES_FILENAME)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as file:
                self.missingPagesCache = {v for v in json.load(file)}

        path = os.path.join(TEMP_DIR, CONTENTS_FILENAME)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as file:
                self.pageContentsCache = {int(k): v for k, v in json.load(file).items()}

        path = os.path.join(TEMP_DIR, PAGE_CATS_FILENAME)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as file:
                self.pageCategoriesCache = {
                    int(k): v for k, v in json.load(file).items()
                }

        path = os.path.join(TEMP_DIR, CAT_MEMBERS_FILENAME)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as file:
                self.categoryMembersCache = {
                    k[1:]
                    if k[0] == "#"
                    else int(k): [
                        CategoryMember(
                            x["id"], x["name"], CategoryMemberType(x["type"])
                        )
                        for x in v
                    ]
                    for k, v in json.load(file).items()
                }

        path = os.path.join(TEMP_DIR, IMAGE_URLS_FILENAME)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as file:
                self.imagesCache = {int(k): v for k, v in json.load(file).items()}

        self.cachedLastYugipediaRead: typing.Optional[datetime.datetime] = None
        cache_version = None
        path = os.path.join(TEMP_DIR, LAST_READ_FILENAME)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as file:
                last_read = json.load(file)
                cache_version = last_read.get("cacheVersion")
                ts_str = last_read.get("lastRead")
                if ts_str:
                    self.cachedLastYugipediaRead = datetime.datetime.fromisoformat(
                        ts_str
                    )

        if cache_version != CACHE_VERSION and self.missingPagesCache:
            logging.warning(
                f"Yugipedia cache version {cache_version} != {CACHE_VERSION}: "
                f"forgetting {len(self.missingPagesCache)} pages marked as missing so they get fetched again"
            )
            self.missingPagesCache.clear()

        if cache_version != CACHE_VERSION:
            galleries = [
                pageid
                for pageid, name in self.idsToNames.items()
                if name.startswith("Set Card Galleries:")
                and pageid in self.pageContentsCache
            ]
            if galleries:
                logging.warning(
                    f"Yugipedia cache version {cache_version} != {CACHE_VERSION}: "
                    f"forgetting {len(galleries)} set card galleries so they get fetched again"
                )
                for pageid in galleries:
                    del self.pageContentsCache[pageid]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, exc_tb):
        self.flushPendingOperations()
        self.saveCachesToDisk()

    def removeFromCache(self, page: typing.Union[int, str]):
        def del_(cache, page):
            if page in cache:
                del cache[page]

        pageid = title = None
        if type(page) is int:
            pageid = page
            title = self.idsToNames.get(page)
        elif type(page) is str:
            title = page
            pageid = self.namesToIDs.get(page)

        if title:
            if title in self.missingPagesCache:
                self.missingPagesCache.remove(title)
            del_(self.namesToIDs, title)
        if pageid:
            if str(pageid) in self.missingPagesCache:
                self.missingPagesCache.remove(str(pageid))
            del_(self.idsToNames, pageid)
            del_(self.pageContentsCache, pageid)
            del_(self.pageCategoriesCache, pageid)
            del_(self.imagesCache, pageid)
            del_(self.categoryMembersCache, pageid)

    def saveCachesToDisk(self):
        os.makedirs(TEMP_DIR, exist_ok=True)

        path = os.path.join(TEMP_DIR, PAGES_FILENAME)
        with open(path, "w", encoding="utf-8") as file:
            json.dump(
                [{"id": k, "name": v} for k, v in self.idsToNames.items()],
                file,
                indent=2,
            )

        path = os.path.join(TEMP_DIR, MISSING_PAGES_FILENAME)
        with open(path, "w", encoding="utf-8") as file:
            json.dump([v for v in self.missingPagesCache], file, indent=2)

        path = os.path.join(TEMP_DIR, CONTENTS_FILENAME)
        with open(path, "w", encoding="utf-8") as file:
            json.dump(
                {str(k): v for k, v in self.pageContentsCache.items()}, file, indent=2
            )

        path = os.path.join(TEMP_DIR, PAGE_CATS_FILENAME)
        with open(path, "w", encoding="utf-8") as file:
            json.dump(
                {str(k): v for k, v in self.pageCategoriesCache.items()}, file, indent=2
            )

        path = os.path.join(TEMP_DIR, CAT_MEMBERS_FILENAME)
        with open(path, "w", encoding="utf-8") as file:
            json.dump(
                {
                    f"#{k}"
                    if type(k) is str
                    else k: [
                        {"id": x.id, "name": x.name, "type": x.type.value} for x in v
                    ]
                    for k, v in self.categoryMembersCache.items()
                },
                file,
                indent=2,
            )

        path = os.path.join(TEMP_DIR, IMAGE_URLS_FILENAME)
        with open(path, "w", encoding="utf-8") as file:
            json.dump({str(k): v for k, v in self.imagesCache.items()}, file, indent=2)

        path = os.path.join(TEMP_DIR, LAST_READ_FILENAME)
        with open(path, "w", encoding="utf-8") as file:
            json.dump(
                {
                    "lastRead": (
                        self.cachedLastYugipediaRead or datetime.datetime.now()
                    ).isoformat(),
                    "cacheVersion": CACHE_VERSION,
                },
                file,
                indent=2,
            )

    def operationsPending(self) -> bool:
        return bool(
            self.pendingGetPageContents
            or self.pendingGetPageCategories
            or self.pendingImages
            or self.pendingGetPageID
        )

    def flushPendingOperations(self):
        while self.operationsPending():
            self._executeGetContentsBatch()
            self._executeGetCategoriesBatch()
            self._executeGetImageURLBatch()
            self._executeGetPageIDBatch()

    def clearCache(self):
        self.categoryMembersCache.clear()
        self.pageCategoriesCache.clear()
        self.pageContentsCache.clear()
        self.imagesCache.clear()
        self.missingPagesCache.clear()

    namesToIDs: typing.Dict[str, int]
    idsToNames: typing.Dict[int, str]

    pageContentsCache: typing.Dict[int, str]
    pendingGetPageContents: typing.Dict[
        typing.Union[str, int], typing.List[typing.Callable[[str], None]]
    ]

    def getPageContents(self, page: typing.Union[str, int]):
        batcher = self

        class GetPageXMLDecorator:
            def __init__(self, callback: typing.Callable[[str], None]) -> None:
                if batcher.use_cache and str(page) in batcher.missingPagesCache:
                    return

                pageid = (
                    page if type(page) is int else batcher.namesToIDs.get(str(page))
                )
                if batcher.use_cache and pageid in batcher.pageContentsCache:
                    callback(batcher.pageContentsCache[pageid])
                else:
                    batcher.pendingGetPageContents.setdefault(pageid or page, [])
                    batcher.pendingGetPageContents[pageid or page].append(callback)
                    if len(batcher.pendingGetPageContents.keys()) >= BATCH_MAX:
                        batcher._executeGetContentsBatch()

            def __call__(self) -> None:
                raise Exception(
                    "Not supposed to call YugipediaBatcher-decorated function!"
                )

        return GetPageXMLDecorator

    def _executeGetContentsBatch(self):
        if not self.pendingGetPageContents:
            return
        pending = {k: v for k, v in self.pendingGetPageContents.items()}
        self.pendingGetPageContents.clear()
        pages = pending.keys()

        def do(pages: typing.Iterable[typing.Union[int, str]]):
            if not pages:
                return
            pageids = [str(p) for p in pages if type(p) is int]
            pagetitles = [str(p) for p in pages if type(p) is str]
            query = {
                "action": "query",
                "export": 1,
                "exportnowrap": 1,
                **({"pageids": "|".join(pageids)} if pageids else {}),
                **({"titles": "|".join(pagetitles)} if pagetitles else {}),
            }
            response_text = make_request(query).text

            for id, title, contents in parse_export(response_text):
                self.namesToIDs[title] = id
                self.idsToNames[id] = title

                self.pageContentsCache[id] = contents
                for callback in pending.get(id, []):
                    callback(contents)
                for callback in pending.get(title, []):
                    callback(contents)
                # MediaWiki export returns canonical titles with spaces; requests may
                # use underscores only in the namespace prefix
                # (e.g. "Card_Artworks:Ash Blossom & Joyous Spring" →
                #       "Card Artworks:Ash Blossom & Joyous Spring").
                # Only replace spaces in the namespace (before ":"), not in the page name.
                colon_idx = title.find(":")
                if colon_idx > 0:
                    title_under = (
                        title[:colon_idx].replace(" ", "_") + title[colon_idx:]
                    )
                else:
                    title_under = title.replace(" ", "_")
                if title_under != title:
                    for callback in pending.get(title_under, []):
                        callback(contents)

        do([p for p in pages if type(p) is int])
        do([p for p in pages if type(p) is str])

        for p in pages:
            if type(p) is int:
                page = p
            else:
                page = self.namesToIDs.get(str(p)) or self.namesToIDs.get(
                    str(p).replace("_", " ")
                )
            if page not in self.pageContentsCache:
                self.missingPagesCache.add(str(p))
                if page is not None:
                    self.missingPagesCache.add(str(page))

    pageCategoriesCache: typing.Dict[int, typing.List[int]]
    pendingGetPageCategories: typing.Dict[
        typing.Union[str, int], typing.List[typing.Callable[[typing.List[int]], None]]
    ]

    def getPageCategories(self, page: typing.Union[str, int]):
        batcher = self

        class GetPageCategoriesDecorator:
            def __init__(
                self, callback: typing.Callable[[typing.List[int]], None]
            ) -> None:
                if batcher.use_cache and str(page) in batcher.missingPagesCache:
                    return

                pageid = (
                    page if type(page) is int else batcher.namesToIDs.get(str(page))
                )
                if batcher.use_cache and pageid in batcher.pageCategoriesCache:
                    callback(batcher.pageCategoriesCache[pageid])
                else:
                    batcher.pendingGetPageCategories.setdefault(pageid or page, [])
                    batcher.pendingGetPageCategories[pageid or page].append(callback)
                    if len(batcher.pendingGetPageCategories.keys()) >= BATCH_MAX:
                        batcher._executeGetCategoriesBatch()

            def __call__(self) -> None:
                raise Exception(
                    "Not supposed to call YugipediaBatcher-decorated function!"
                )

        return GetPageCategoriesDecorator

    def _executeGetCategoriesBatch(self):
        if not self.pendingGetPageCategories:
            return
        pending = {k: v for k, v in self.pendingGetPageCategories.items()}
        self.pendingGetPageCategories.clear()
        pages = pending.keys()

        def do(pages: typing.Iterable[typing.Union[int, str]]):
            if not pages:
                return
            pageids = [str(p) for p in pages if type(p) is int]
            pagetitles = [str(p) for p in pages if type(p) is str]
            query = {
                "action": "query",
                "prop": "categories",
                **({"pageids": "|".join(pageids)} if pageids else {}),
                **({"titles": "|".join(pagetitles)} if pagetitles else {}),
            }

            cats_got: typing.Dict[int, typing.List[int]] = {}

            for result_page in paginate_query(query):
                for result in result_page["pages"]:
                    if result.get("missing") or result.get("invalid"):
                        self.missingPagesCache.add(
                            str(result.get("title") or result.get("pageid") or "")
                        )
                        continue

                    self.namesToIDs[result["title"]] = result["pageid"]
                    self.idsToNames[result["pageid"]] = result["title"]
                    cats_got.setdefault(result["pageid"], [])

                    if "categories" not in result:
                        continue

                    unknown_cats = [
                        x["title"]
                        for x in result["categories"]
                        if x["title"] not in self.namesToIDs
                    ]
                    if unknown_cats:
                        query2 = {
                            "action": "query",
                            "titles": "|".join(unknown_cats),
                        }
                        for result2_page in paginate_query(query2):
                            for result2 in result2_page["pages"]:
                                if "pageid" not in result2:
                                    continue
                                self.namesToIDs[result2["title"]] = result2["pageid"]
                                self.idsToNames[result2["pageid"]] = result2["title"]

                    cats_got[result["pageid"]].extend(
                        [
                            self.namesToIDs[x["title"]]
                            for x in result["categories"]
                            if x["title"] in self.namesToIDs
                        ]
                    )

            for pageid, cats in cats_got.items():
                self.pageCategoriesCache[pageid] = cats
                for callback in pending.get(pageid, []):
                    callback(cats)
                for callback in pending.get(self.idsToNames[pageid], []):
                    callback(cats)

        do([p for p in pages if type(p) is int])
        do([p for p in pages if type(p) is str])

    categoryMembersCache: typing.Dict[
        typing.Union[str, int], typing.List[CategoryMember]
    ]

    def _populateCatMembers(
        self, page: typing.Union[str, int]
    ) -> typing.Optional[typing.Union[int, str]]:
        pageid = None
        query = {
            "action": "query",
            "list": "categorymembers",
            **(
                {
                    "cmtitle": page,
                }
                if type(page) is str
                else {}
            ),
            **(
                {
                    "cmpageid": page,
                }
                if type(page) is int
                else {}
            ),
            **(
                {
                    "titles": page,
                }
                if type(page) is str
                else {}
            ),
            **(
                {
                    "pageids": page,
                }
                if type(page) is int
                else {}
            ),
            "cmlimit": "max",
            "cmprop": "ids|title|type",
            "cmtype": "page|subcat",  # CRITICAL: Must specify to get all members
        }

        members: typing.List[CategoryMember] = []
        for results in paginate_query(query):
            for result in results.get("pages") or []:
                if result.get("missing") or result.get("invalid"):
                    self.missingPagesCache.add(
                        str(result.get("title") or result.get("pageid") or "")
                    )
                    if result.get("invalid"):
                        continue
                pageid = result.get("pageid", page)
                self.categoryMembersCache[pageid] = members
                if "pageid" in result and "title" in result:
                    self.namesToIDs[result["title"]] = result["pageid"]
                    self.idsToNames[result["pageid"]] = result["title"]
            for result in results["categorymembers"]:
                if result.get("missing") or result.get("invalid"):
                    self.missingPagesCache.add(
                        str(result.get("title") or result.get("pageid") or "")
                    )
                    continue
                members.append(
                    CategoryMember(
                        result["pageid"],
                        result["title"],
                        CategoryMemberType(result["type"]),
                    )
                )

        return pageid

    def getCategoryMembers(self, page: typing.Union[str, int]):
        batcher = self

        class GetCatMemDecorator:
            def __init__(
                self, callback: typing.Callable[[typing.List[int]], None]
            ) -> None:
                pageid = (
                    page
                    if type(page) is int
                    else batcher.namesToIDs.get(str(page), page)
                )

                if not batcher.use_cache or pageid not in batcher.categoryMembersCache:
                    catid = batcher._populateCatMembers(page)
                    pageid = catid if catid is not None else pageid

                callback(
                    [
                        x.id
                        for x in batcher.categoryMembersCache.get(pageid, [])
                        if x.type == CategoryMemberType.PAGE
                    ]
                )

            def __call__(self) -> None:
                raise Exception(
                    "Not supposed to call YugipediaBatcher-decorated function!"
                )

        return GetCatMemDecorator

    def getSubcategories(self, page: typing.Union[str, int]):
        batcher = self

        class GetCatMemDecorator:
            def __init__(
                self, callback: typing.Callable[[typing.List[int]], None]
            ) -> None:
                pageid = (
                    page
                    if type(page) is int
                    else batcher.namesToIDs.get(str(page), page)
                )

                if not batcher.use_cache or pageid not in batcher.categoryMembersCache:
                    catid = batcher._populateCatMembers(page)
                    pageid = catid if catid is not None else pageid

                callback(
                    [
                        x.id
                        for x in batcher.categoryMembersCache.get(pageid, [])
                        if x.type == CategoryMemberType.SUBCAT
                    ]
                )

            def __call__(self) -> None:
                raise Exception(
                    "Not supposed to call YugipediaBatcher-decorated function!"
                )

        return GetCatMemDecorator

    def getCategoryMembersRecursive(self, page: typing.Union[str, int]):
        batcher = self

        class GetCatMemDecorator:
            def __init__(
                self, callback: typing.Callable[[typing.List[int]], None]
            ) -> None:
                result = []

                @batcher.getCategoryMembers(page)
                def getMembers(members: typing.List[int]):
                    result.extend(members)

                @batcher.getSubcategories(page)
                def getSubcats(members: typing.List[int]):
                    for member in members:

                        @batcher.getCategoryMembersRecursive(member)
                        def recur(members: typing.List[int]):
                            result.extend(members)

                callback(result)

            def __call__(self) -> None:
                raise Exception(
                    "Not supposed to call YugipediaBatcher-decorated function!"
                )

        return GetCatMemDecorator

    videoGameTitles: typing.Dict[str, typing.Dict[str, str]]
    imagesCache: typing.Dict[int, str]
    pendingImages: typing.Dict[
        typing.Union[int, str], typing.List[typing.Callable[[str], None]]
    ]

    def getImageURL(self, page: typing.Union[str, int]):
        batcher = self

        class GetImageDecorator:
            def __init__(self, callback: typing.Callable[[str], None]) -> None:
                if batcher.use_cache and str(page) in batcher.missingPagesCache:
                    return

                pageid = (
                    page if type(page) is int else batcher.namesToIDs.get(str(page))
                )
                if batcher.use_cache and pageid in batcher.imagesCache:
                    callback(batcher.imagesCache[pageid])
                else:
                    batcher.pendingImages.setdefault(pageid or page, [])
                    batcher.pendingImages[pageid or page].append(callback)
                    if len(batcher.pendingImages.keys()) >= BATCH_MAX:
                        batcher._executeGetImageURLBatch()

            def __call__(self) -> None:
                raise Exception(
                    "Not supposed to call YugipediaBatcher-decorated function!"
                )

        return GetImageDecorator

    def _executeGetImageURLBatch(self):
        if not self.pendingImages:
            return
        pending = {k: v for k, v in self.pendingImages.items()}
        self.pendingImages.clear()
        pages = pending.keys()

        def do(pages: typing.Iterable[typing.Union[int, str]]):
            if not pages:
                return
            pageids = [str(p) for p in pages if type(p) is int]
            pagetitles = [str(p) for p in pages if type(p) is str]
            query = {
                "action": "query",
                "prop": "imageinfo",
                **({"pageids": "|".join(pageids)} if pageids else {}),
                **({"titles": "|".join(pagetitles)} if pagetitles else {}),
                "iiprop": "url",
            }
            for result_page in paginate_query(query):
                for result in result_page["pages"]:
                    if result.get("missing") or result.get("invalid"):
                        self.missingPagesCache.add(
                            str(result.get("title") or result.get("pageid") or "")
                        )
                        continue

                    title = result["title"]
                    pageid = result["pageid"]

                    self.namesToIDs[title] = pageid
                    self.idsToNames[pageid] = title

                    if "imageinfo" not in result:
                        # this happens if an image metadata exists but no actual file with a URL; ignore it
                        # logging.warn(f"Page is not an image file: {title}")
                        self.missingPagesCache.add(title)
                        self.missingPagesCache.add(str(pageid))
                        continue

                    for image in result["imageinfo"]:
                        if image.get("filemissing"):
                            # We can't download licensed images.
                            # This is their (bad) way of telling us that.
                            self.missingPagesCache.add(title)
                            self.missingPagesCache.add(str(pageid))
                            # logging.warn(f"Image file cannot be accessed: {title}")
                            continue
                        if "url" not in image:
                            logging.warn(
                                f"Found strange response from server for image URL: {json.dumps(image)}"
                            )
                            continue
                        url = image["url"]
                        self.imagesCache[pageid] = url
                        for callback in pending.get(pageid, []):
                            callback(url)
                        for callback in pending.get(title, []):
                            callback(url)

        do([p for p in pages if type(p) is int])
        do([p for p in pages if type(p) is str])

    pendingGetPageID: typing.Dict[
        typing.Union[int, str], typing.List[typing.Callable[[int, str], None]]
    ]

    def getPageID(self, page: typing.Union[str, int]):
        batcher = self
        # the API drops these from titles, and wouldn't report the title we asked for
        if type(page) is str:
            page = strip_invisible_chars(page)

        class GetIDDecorator:
            def __init__(self, callback: typing.Callable[[int, str], None]) -> None:
                if batcher.use_cache and str(page) in batcher.missingPagesCache:
                    return

                # not a valid title, and the API would read it as several of them
                if "|" in str(page):
                    logging.warning(f"Invalid page title: {page}")
                    return

                pageid = (
                    page if type(page) is int else batcher.namesToIDs.get(str(page))
                )
                # we make the dangerous assumption here that page IDs and internal titles never change
                # (that is, we ignore batcher.use_cache)
                if page in batcher.namesToIDs:
                    callback(batcher.namesToIDs[page], page)
                elif page in batcher.idsToNames:
                    callback(page, batcher.idsToNames[page])
                else:
                    batcher.pendingGetPageID.setdefault(pageid or page, [])
                    batcher.pendingGetPageID[pageid or page].append(callback)
                    if len(batcher.pendingGetPageID.keys()) >= BATCH_MAX:
                        batcher._executeGetPageIDBatch()

            def __call__(self) -> None:
                raise Exception(
                    "Not supposed to call YugipediaBatcher-decorated function!"
                )

        return GetIDDecorator

    def _executeGetPageIDBatch(self):
        if not self.pendingGetPageID:
            return
        pending = {k: v for k, v in self.pendingGetPageID.items()}
        self.pendingGetPageID.clear()
        pages = pending.keys()

        def do(pages: typing.Iterable[typing.Union[int, str]]):
            if not pages:
                return
            pageids = [str(p) for p in pages if type(p) is int]
            pagetitles = [str(p) for p in pages if type(p) is str]
            query = {
                "action": "query",
                "redirects": "1",
                **({"pageids": "|".join(pageids)} if pageids else {}),
                **({"titles": "|".join(pagetitles)} if pagetitles else {}),
            }
            redirects: typing.Dict[str, str] = {}
            for result_page in paginate_query(query):
                for redirect in result_page.get("redirects", []):
                    redirects[redirect["from"]] = redirect["to"]

                for result in result_page["pages"]:
                    if result.get("missing") or result.get("invalid"):
                        self.missingPagesCache.add(
                            str(result.get("title") or result.get("pageid") or "")
                        )
                        continue

                    pageid = result["pageid"]
                    title = result["title"]

                    self.namesToIDs[title] = pageid
                    self.idsToNames[pageid] = title

                    for callback in pending.get(pageid, []):
                        callback(pageid, title)
                    for callback in pending.get(title, []):
                        callback(pageid, title)
            for from_, to_ in redirects.items():
                if to_ in self.namesToIDs:
                    pageid = self.namesToIDs[to_]

                    self.namesToIDs[from_] = pageid

                    for callback in pending.get(from_, []):
                        callback(pageid, to_)
                else:
                    self.missingPagesCache.add(from_)

        do([p for p in pages if type(p) is int])
        do([p for p in pages if type(p) is str])
