"""BlinkDrama and Melolo (on FreeDrama): seroval, parsing, discovery, offline.

Fixtures are real responses captured with the project's user-agent on
2027-01-01 -- freedrama.ai answers plain HTTP with 200, no challenge:

  * `freedrama_blinkdrama_listing_p1`: a full listing page (50 of 9,260).
  * `freedrama_melolo_listing_p19`: Melolo's last, short page (11 of 911).
  * `freedrama_blinkdrama_detail`, `freedrama_melolo_detail`: watch pages.
  * `freedrama_detail_404`: the bare-UUID URL, which the site does not route.

Listing walks are driven by synthetic pages built in the same seroval shape,
so pagination edges can be pinned without capturing a whole catalogue.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from app.fetch.types import RawDoc, Verdict
from app.sources import blinkdrama, freedrama, melolo
from app.sources.base import Mode, Ref, watch_url
from app.sources.freedrama import hydrated, parse_seroval, show_path
from app.sources.registry import ADAPTERS, PLATFORM_KEYS, load

BLINK_ID = "c53b8e59-48bf-47f9-bc2d-4feebe5515b8"
BLINK_URL = "https://freedrama.ai/en/show/too-late-mafia-queen-i-paid-you-back-triple-c53b8e59/1"
BLINK_TITLE = "Too Late, Mafia Queen: I Paid You Back Triple"
MELOLO_ID = "05e6410b-5935-4668-acff-ec2f6185a3e1"
MELOLO_URL = "https://freedrama.ai/en/show/guarded-by-a-queen-2-05e6410b/1"
#: A title in the blinkdrama fixture's `similar` list -- never this record.
SIMILAR_ID = "550ae4f6-ab66-4acf-a7c7-d488a7018f5c"


@pytest.fixture
def blink(fixture):
    return blinkdrama.parse_detail(fixture("freedrama_blinkdrama_detail"))


@pytest.fixture
def mel(fixture):
    return melolo.parse_detail(fixture("freedrama_melolo_detail"))


# --- seroval -----------------------------------------------------------------


def test_literals_booleans_null_and_numbers() -> None:
    table = parse_seroval(
        '$R[0]={t:!0,f:!1,n:null,u:void 0,i:42,neg:-7,fl:1.5,e:2e3,z:0,w:true}'
    )
    assert table[0] == {
        "t": True, "f": False, "n": None, "u": None, "i": 42, "neg": -7,
        "fl": 1.5, "e": 2000.0, "z": 0, "w": True,
    }
    assert table[0]["t"] is True and table[0]["f"] is False


def test_nested_assignments_register_and_back_references_resolve_to_the_same_object() -> None:
    table = parse_seroval(
        '$R[0]={cat:$R[1]={name:"Romance",slug:"romance"},tags:$R[2]=[]};'
        '$R[3]={cat:$R[1],tags:$R[2],more:[$R[1],$R[1]]}'
    )
    assert table[1] == {"name": "Romance", "slug": "romance"}
    assert table[3]["cat"] is table[1] is table[0]["cat"]
    assert table[3]["tags"] is table[2] == []
    assert table[3]["more"] == [table[1], table[1]]


def test_a_reference_before_its_assignment_still_resolves() -> None:
    table = parse_seroval('$R[0]={later:$R[5]};$R[5]={v:1}')
    assert table[0]["later"] == {"v": 1}


def test_a_missing_reference_is_none_and_a_cycle_does_not_recurse() -> None:
    table = parse_seroval('$R[0]={gone:$R[99]};$R[1]={self:$R[1]};$R[2]=$R[3];$R[3]=$R[2]')
    assert table[0] == {"gone": None}
    assert table[1]["self"] is table[1]
    assert table[2] is None and table[3] is None


def test_strings_decode_js_escapes() -> None:
    table = parse_seroval(
        r'$R[0]=["a\"b","back\\slash","line\nbreak","tab\tx","café",'
        r'"😀","\u{1F600}","\x3C/script>",'
        r"'single \'q\''"
        r',"日本語","sl\/ash"]'
    )
    assert table[0] == [
        'a"b', "back\\slash", "line\nbreak", "tab\tx", "café",
        "\U0001F600", "\U0001F600", "</script>", "single 'q'", "日本語", "sl/ash",
    ]


def test_empty_containers_holes_and_quoted_keys() -> None:
    table = parse_seroval('$R[0]={a:[],b:{},"quoted key":1,c:[,1,,],d:[1,2,]}')
    assert table[0] == {"a": [], "b": {}, "quoted key": 1, "c": [None, 1, None], "d": [1, 2]}


def test_code_is_skipped_but_literals_inside_it_are_found() -> None:
    script = (
        "self.$R=self.$R||[];"
        '_$HY.r["k"]=$R[0]=($R[1]=($R[2]=() => {\n let e = { p: 0 };\n return e;\n})()).p;'
        "(($R[9]=(e, t) => { e.s(t); })($R[1],$R[10]={ok:!0}),Object.freeze($R[10]),$R[1]);"
        "$R[11]=alert(1);$R[12]=$R[2]();"
    )
    table = parse_seroval(script)
    assert table[10] == {"ok": True}
    # Code is never a value: no function, no call result, nothing evaluated.
    for index in (0, 1, 2, 9, 11, 12):
        assert index not in table, index


def test_an_assignment_spelled_inside_a_string_is_not_an_assignment() -> None:
    table = parse_seroval(
        '$R[0]={synopsis:"he typed $R[7]={evil:!0} and \\"$R[8]=1\\" into a chat"}'
    )
    assert set(table) == {0}
    assert table[0]["synopsis"] == 'he typed $R[7]={evil:!0} and "$R[8]=1" into a chat'
    # And a hydration key's string is skipped the same way.
    assert parse_seroval('_$HY.r["x[\\"$R[3]=1\\"]"]=1;') == {}


def test_a_malformed_literal_is_dropped_without_losing_its_neighbours() -> None:
    table = parse_seroval('$R[0]={a:1,b:};$R[1]={fine:!0}')
    assert 0 not in table
    assert table[1] == {"fine": True}


def test_hydrated_maps_query_keys_to_their_results() -> None:
    script = (
        '<script>self.$R=self.$R||[];'
        '_$HY.r["first[0]"]=$R[0]=($R[1]=($R[2]=() => {})()).p;'
        '_$HY.r["second[\\"a-b\\"]"]=$R[3]=($R[4]=$R[2]()).p;'
        '_$HY.r["never[0]"]=$R[5]=($R[6]=$R[2]()).p;'
        '(($R[9]=(e, t) => {})($R[1],$R[10]={v:1}),$R[1]);'
        '</script><p>between</p><script>'
        '$R[9]($R[4],$R[11]={list:$R[12]=[$R[10]]});'
        '</script>'
    )
    raw = RawDoc(url="https://freedrama.ai/en/x", status=200, headers={}, body=script.encode())
    queries = hydrated(raw)
    assert queries == {"first[0]": {"v": 1}, 'second["a-b"]': {"list": [{"v": 1}]}}
    assert queries['second["a-b"]']["list"][0] is queries["first[0]"]


def test_real_pages_hydrate_their_queries_by_name(fixture) -> None:
    listing = hydrated(fixture("freedrama_blinkdrama_listing_p1"))
    key = next(k for k in listing if k.startswith("categories-page["))
    assert '"providers":["blinkdrama"]' in key
    assert listing[key]["total"] == 9260
    detail = hydrated(fixture("freedrama_blinkdrama_detail"))
    key = next(k for k in detail if k.startswith("episodeSeries["))
    assert key == 'episodeSeries["too-late-mafia-queen-i-paid-you-back-triple-c53b8e59"]'
    assert detail[key]["provider"]["slug"] == "blinkdrama"


# --- registration and schedule ----------------------------------------------


@pytest.mark.parametrize(("module", "key", "studio"), [
    (blinkdrama, "blinkdrama", "BlinkDrama"),
    (melolo, "melolo", "Melolo"),
])
def test_registered_as_platforms_and_the_engine_is_not(module, key, studio) -> None:
    from app.fetch.types import RateSpec
    from app.precedence import PLATFORM

    assert ADAPTERS[key] == f"app.sources.{key}"
    assert key in PLATFORM_KEYS
    assert "freedrama" not in ADAPTERS and "freedrama" not in PLATFORM_KEYS
    assert load(key) is module
    assert module.KEY == key
    assert module.STUDIO_NAME == studio
    assert module.KIND == PLATFORM
    assert module.BASE_URL == "https://freedrama.ai"
    assert module.RATE == RateSpec(concurrency=1, min_interval=1.5)
    assert module.USES_FLARESOLVERR is False
    assert module.preflight(object()) is None and module.roster(object()) is None


def test_both_registered_into_a_fresh_database(tmp_path) -> None:
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from app.models import Base, Source
    from app.sources.registry import register_all

    engine = create_engine(f"sqlite:///{tmp_path}/reg.db", future=True)
    Base.metadata.create_all(engine)
    with Session(engine, future=True) as session:
        register_all(session)
        rows = {s.key: s for s in session.scalars(select(Source))}
    for key in ("blinkdrama", "melolo"):
        assert rows[key].watch_url_template == "https://freedrama.ai/en/show/show-{external_id:.8}/1"
        assert json.loads(rows[key].config_json) == {"kind": "platform"}


def test_scheduled_daily_incremental_and_weekly_full_on_the_free_nights() -> None:
    from app.jobs.daemon import SCHEDULE
    from app.models import JobType

    for key, night in (("melolo", 4), ("blinkdrama", 6)):
        mine = [(e.job_type, e.weekday) for e in SCHEDULE if e.source_key == key]
        assert (JobType.INCREMENTAL, None) in mine, key
        assert (JobType.FULL_CATALOG, night) in mine, key
        assert len(mine) == 2, key
    weekly = [e.weekday for e in SCHEDULE if e.weekday is not None]
    assert len(weekly) == len(set(weekly)), "no two weekly jobs share a night"


ROBOTS = """User-agent: *
Allow: /
Disallow: /api/
Disallow: /media/
Disallow: /u/
Disallow: /c/

User-agent: ClaudeBot
User-agent: GPTBot
Crawl-delay: 5
Allow: /
Disallow: /api/
Disallow: /media/
Disallow: /u/
Disallow: /c/
"""


@pytest.mark.parametrize("module", [blinkdrama, melolo])
def test_crawl_paths_are_allowed_and_forbidden_paths_are_the_robots_ones(module) -> None:
    from protego import Protego

    from app.config import settings

    assert module.FORBIDDEN_PATHS == ("/api/", "/media/", "/u/", "/c/")
    parser = Protego.parse(ROBOTS)
    for path in module.CRAWL_PATHS:
        assert not path.startswith(module.FORBIDDEN_PATHS), path
        assert parser.can_fetch(f"https://freedrama.ai{path}", settings.user_agent), path
    # Our user-agent is not one of the AI crawlers given a crawl delay.
    assert parser.crawl_delay(settings.user_agent) is None


# --- urls --------------------------------------------------------------------


def test_watch_url_is_rendered_from_the_uuid_alone() -> None:
    for module in (blinkdrama, melolo):
        assert module.WATCH_URL_TEMPLATE == "https://freedrama.ai/en/show/show-{external_id:.8}/1"
        assert watch_url(module.WATCH_URL_TEMPLATE, BLINK_ID) == (
            "https://freedrama.ai/en/show/show-c53b8e59/1"
        )
    assert blinkdrama.detail_url(BLINK_ID) == "https://freedrama.ai/en/show/show-c53b8e59/1"
    assert melolo.listing_url(19) == "https://freedrama.ai/en/categories/app/melolo?page=19"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (BLINK_URL, ("en", "too-late-mafia-queen-i-paid-you-back-triple", "c53b8e59", 1)),
        ("https://freedrama.ai/en/show/some-title-c53b8e59", ("en", "some-title", "c53b8e59", None)),
        ("https://www.freedrama.ai/en/show/show-c53b8e59/1/", ("en", "show", "c53b8e59", 1)),
        ("/show/guarded-by-a-queen-2-05e6410b", ("", "guarded-by-a-queen-2", "05e6410b", None)),
        # Forms the site does not route, other hosts, other pages.
        (f"https://freedrama.ai/en/show/{BLINK_ID}/1", None),
        ("https://freedrama.ai/en/show/c53b8e59/1", None),
        ("https://freedrama.ai/en/categories/app/melolo?page=2", None),
        ("https://example.com/en/show/some-title-c53b8e59/1", None),
    ],
)
def test_show_path(url: str, expected) -> None:
    assert show_path(url) == expected


def test_detail_and_listing_predicates() -> None:
    assert blinkdrama.is_detail_url(BLINK_URL)
    assert not blinkdrama.is_detail_url("/show/x-c53b8e59")
    assert not blinkdrama.is_detail_url("https://freedrama.ai/es/show/x-c53b8e59/1")
    assert blinkdrama.is_listing_url(blinkdrama.listing_url(3))
    assert not blinkdrama.is_listing_url(melolo.listing_url(3))
    assert not blinkdrama.is_listing_url("https://freedrama.ai/en/categories/app/blinkdrama-x")
    assert blinkdrama.id8_from_url(BLINK_URL) == "c53b8e59"


# --- listing -----------------------------------------------------------------


def test_full_listing_page(fixture) -> None:
    records = blinkdrama.parse_listing(fixture("freedrama_blinkdrama_listing_p1"))
    assert len(records) == freedrama.PAGE_SIZE == 50
    assert len({r.external_id for r in records}) == 50
    first = records[0]
    assert first.external_id == BLINK_ID
    assert first.title == BLINK_TITLE
    assert first.url == BLINK_URL
    assert first.lang == "en"
    assert first.episode_count == 35
    assert first.first_paid_episode == 11
    assert first.synopsis is None, "the listing's empty synopsis is absent, not ''"
    assert first.poster_url == (
        f"https://cdn.freedrama.ai/public/series/{BLINK_ID}/poster/vertical.jpg"
    )
    for record in records:
        assert freedrama._UUID.match(record.external_id)
        found = show_path(record.url)
        assert found and found[0] == "en" and found[2] == record.external_id[:8]
        assert record.url.endswith("/1")
        assert record.episodes == [] and record.cast == []


def test_short_last_listing_page(fixture) -> None:
    records = melolo.parse_listing(fixture("freedrama_melolo_listing_p19"))
    assert len(records) == 11 < freedrama.PAGE_SIZE
    assert all(r.lang == "en" for r in records)


def test_a_listing_for_another_provider_is_refused(fixture) -> None:
    with pytest.raises(freedrama.ProviderMismatch, match="melolo"):
        blinkdrama.parse_listing(fixture("freedrama_melolo_listing_p19"))
    with pytest.raises(freedrama.ProviderMismatch, match="blinkdrama"):
        melolo.parse_listing(fixture("freedrama_blinkdrama_listing_p1"))


# --- detail ------------------------------------------------------------------


def test_blinkdrama_detail(blink) -> None:
    assert blink.external_id == BLINK_ID
    assert blink.title == BLINK_TITLE
    assert blink.url == BLINK_URL
    assert blink.lang == "en"
    assert blink.synopsis.startswith("At twelve, Cole loses his parents.")
    assert "\n" in blink.synopsis and "—" in blink.synopsis, "escapes decoded, not left raw"
    assert blink.poster_url == f"https://cdn.freedrama.ai/public/series/{BLINK_ID}/poster/vertical.jpg"
    assert blink.episode_count == 35
    assert blink.first_paid_episode == 11
    assert blink.year is None and blink.imdb_tconst is None
    assert blink.cast == []
    assert blink.tags[0] == ("blinkdrama.category", "Mafia & Gangsters")
    assert ("blinkdrama.tag", "Dark Romance") in blink.tags
    assert ("blinkdrama.mark", "for-men") in blink.tags
    assert len(blink.tags) == len(set(blink.tags)), "category is not repeated from categories"


def test_blinkdrama_episodes(blink) -> None:
    episodes = blink.episodes
    assert len(episodes) == 35 == blink.episode_count
    assert [e.number for e in episodes] == list(range(1, 36))
    first = episodes[0]
    assert first.external_id == "5ee5eb4f-4940-413a-96c7-a406babe2210"
    assert first.duration_ms == 122_000
    assert first.name is None, "an empty episode title is absent"
    assert first.still_url == (
        f"https://cdn.freedrama.ai/public/series/{BLINK_ID}/episodes/0001/still.jpg"
    )
    assert first.published_at == datetime(2026, 12, 21, 20, 16, 17, 795000, tzinfo=UTC)
    assert [e.is_free for e in episodes] == [True] * 10 + [False] * 25
    assert episodes[-1].duration_ms == 51_000
    assert len({e.external_id for e in episodes}) == 35


def test_melolo_detail(mel) -> None:
    assert mel.external_id == MELOLO_ID
    assert mel.title == "Guarded by a Queen"
    assert mel.url == MELOLO_URL
    assert mel.lang == "en"
    assert mel.synopsis.startswith("Sophia was a legendary god of war")
    assert mel.poster_url == f"https://cdn.freedrama.ai/public/series/{MELOLO_ID}/poster/vertical.jpg"
    assert mel.episode_count == 76 == len(mel.episodes)
    assert mel.first_paid_episode == 11
    assert [e.number for e in mel.episodes] == list(range(1, 77))
    assert all(t[0].startswith("melolo.") for t in mel.tags)
    assert all(e.published_at and e.published_at.tzinfo for e in mel.episodes)


def test_the_similar_list_never_reaches_the_record(fixture, blink) -> None:
    payload = blinkdrama.PROVIDER.detail_payload(fixture("freedrama_blinkdrama_detail"))
    assert any(s["id"] == SIMILAR_ID for s in payload["similar"])
    assert SIMILAR_ID not in repr(blink)
    assert "Too Late, My Mafia Love" not in repr(blink)


def test_no_video_or_player_url_reaches_the_record(blink, mel) -> None:
    for record in (blink, mel):
        blob = repr(record)
        assert ".mp4" not in blob and ".m3u8" not in blob
        # The fixtures' `posters.clip` (an mp4 upstream) is scrubbed to this placeholder.
        assert "example.invalid" not in blob and "clip.placeholder" not in blob
        assert "t.me/" not in blob and "/media/" not in blob


def test_fixtures_carry_no_real_video_url(fixture) -> None:
    from pathlib import Path

    bodies = sorted((Path(__file__).parent / "fixtures").glob("freedrama_*.body"))
    assert bodies
    for path in bodies:
        text = path.read_text("utf-8", "replace").lower()
        assert ".mp4" not in text and ".m3u8" not in text, path.name
    # The placeholder stands where each clip was, so the payload shape is unchanged.
    payload = blinkdrama.PROVIDER.detail_payload(fixture("freedrama_blinkdrama_detail"))
    assert payload["series"]["posters"]["clip"] == "https://example.invalid/clip.placeholder"


@pytest.mark.parametrize(("module", "name", "other"), [
    (blinkdrama, "freedrama_melolo_detail", "melolo"),
    (melolo, "freedrama_blinkdrama_detail", "blinkdrama"),
])
def test_another_providers_detail_page_is_refused(fixture, module, name, other) -> None:
    with pytest.raises(freedrama.ProviderMismatch, match=other):
        module.parse_detail(fixture(name))


def test_a_detail_page_without_a_provider_is_refused(fixture) -> None:
    raw = fixture("freedrama_blinkdrama_detail")
    body = raw.body.replace(b',provider:$R[54]={slug:"blinkdrama"', b',provider:$R[54]={other:"x"', 1)
    assert body != raw.body
    with pytest.raises(freedrama.ProviderMismatch, match="provider-less"):
        blinkdrama.parse_detail(RawDoc(url=raw.url, status=200, headers=raw.headers, body=body))


def test_a_page_for_another_title_than_the_url_names_is_refused(fixture) -> None:
    raw = fixture("freedrama_blinkdrama_detail")
    moved = RawDoc(url="https://freedrama.ai/en/show/something-else-deadbeef/1",
                   status=200, headers=raw.headers, body=raw.body)
    with pytest.raises(freedrama.NoStructuredData, match="deadbeef"):
        blinkdrama.parse_detail(moved)


def test_a_page_in_another_language_is_refused(fixture) -> None:
    raw = fixture("freedrama_blinkdrama_detail")
    spanish = RawDoc(url=raw.url.replace("/en/", "/es/"), status=200, headers=raw.headers,
                     body=raw.body)
    with pytest.raises(freedrama.NoStructuredData, match="/en/"):
        blinkdrama.parse_detail(spanish)


def test_a_page_without_structured_data_raises() -> None:
    raw = RawDoc(url=BLINK_URL, status=200, headers={}, body=b"<html><body>hi</body></html>")
    with pytest.raises(freedrama.NoStructuredData):
        blinkdrama.parse_detail(raw)


def test_cast_is_mapped_when_published(fixture) -> None:
    """Every title sampled publishes `cast: []`; this pins the mapping anyway."""
    raw = fixture("freedrama_melolo_detail")
    body = raw.body.replace(
        b"cast:$R[48]=[]",
        b'cast:$R[48]=[{name:"Ana Li",role:"Sophia",kind:"actor"},'
        b'{name:"Bo Chen",role:null,kind:"director"},{name:"Ana Li",role:"x",kind:"actor"},'
        b'{name:"",role:"y",kind:"actor"}]',
        1,
    )
    assert body != raw.body
    record = melolo.parse_detail(RawDoc(url=raw.url, status=200, headers=raw.headers, body=body))
    assert [(c.external_id, c.name, c.role, c.billing_order) for c in record.cast] == [
        ("name:Ana Li", "Ana Li", "actor", 0),
        ("name:Bo Chen", "Bo Chen", "director", 1),
    ]


def test_first_paid_episode_comes_from_the_rows_then_from_free_episodes() -> None:
    def page(episodes: str, free: str = "10", count: str = "3") -> RawDoc:
        script = (
            '<script>_$HY.r["episodeSeries[\\"t-c53b8e59\\"]"]=$R[0]=($R[1]=$R[2]()).p;'
            f'(($R[3]=(e, t) => {{}})($R[1],$R[4]={{series:{{id:"{BLINK_ID}",'
            f'path:"/show/t-c53b8e59",title:"T",episodeCount:{count},freeEpisodes:{free}}},'
            f'provider:{{slug:"blinkdrama"}},episodes:[{episodes}]}}),$R[1]);</script>'
        )
        return RawDoc(url="https://freedrama.ai/en/show/t-c53b8e59/1", status=200,
                      headers={}, body=script.encode())

    def ep(n: int, lock: str) -> str:
        return f'{{id:"00000000-0000-4000-8000-00000000000{n}",ordinal:{n},lock:"{lock}"}}'

    rows = ",".join([ep(1, "free"), ep(2, "none"), ep(3, "none")])
    assert blinkdrama.parse_detail(page(rows, free="5")).first_paid_episode == 2
    # Every listed episode free and the list complete: nothing is paid.
    rows = ",".join(ep(n, "free") for n in (1, 2, 3))
    assert blinkdrama.parse_detail(page(rows)).first_paid_episode is None
    # No rows: `freeEpisodes` stands.
    assert blinkdrama.parse_detail(page("", free="2", count="9")).first_paid_episode == 3
    assert blinkdrama.parse_detail(page("", free="9", count="9")).first_paid_episode is None


# --- classification ----------------------------------------------------------

CF_INTERSTITIAL = (
    b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>"
    b"<script>window._cf_chl_opt={cvId:'3'};</script></body></html>"
)


def _doc(status: int, body: bytes = b"x", url: str = BLINK_URL) -> RawDoc:
    return RawDoc(url=url, status=status, headers={"content-type": "text/html"}, body=body)


def test_real_fixtures_classify(fixture) -> None:
    for name in ("freedrama_blinkdrama_listing_p1", "freedrama_melolo_listing_p19",
                 "freedrama_blinkdrama_detail", "freedrama_melolo_detail"):
        assert freedrama.classify(fixture(name)) is Verdict.OK, name
    assert freedrama.classify(fixture("freedrama_detail_404")) is Verdict.NOT_FOUND


def test_status_and_challenge_verdicts() -> None:
    assert freedrama.classify(_doc(429)) is Verdict.RATE_LIMITED
    assert freedrama.classify(_doc(403, CF_INTERSTITIAL)) is Verdict.CHALLENGE
    assert freedrama.classify(_doc(200, CF_INTERSTITIAL)) is Verdict.CHALLENGE
    assert freedrama.classify(_doc(503)) is Verdict.CHALLENGE
    assert freedrama.classify(_doc(500)) is Verdict.ERROR
    assert freedrama.classify(_doc(0)) is Verdict.ERROR
    assert freedrama.classify(_doc(200, b"")) is Verdict.EMPTY
    # A 200 carrying neither query means the markup changed: not OK.
    assert freedrama.classify(_doc(200, b"<html><body>changed</body></html>")) is Verdict.EMPTY


# --- discovery ---------------------------------------------------------------


def _uuid(n: int) -> str:
    return f"{n:08x}-0000-4000-8000-000000000000"


def _listing_html(provider: str, ids: list[int], total: int) -> str:
    items = ",".join(
        f'{{id:"{_uuid(n)}",slug:"t{n}",path:"/show/t{n}-{_uuid(n)[:8]}",title:"T{n}",'
        f'episodeCount:20,freeEpisodes:10,category:$R[20],posters:{{vertical:"https://cdn.freedrama.ai/{n}.jpg"}}}}'
        for n in ids
    )
    key = (
        '{\\"audio\\":[],\\"limit\\":50,\\"providers\\":[\\"' + provider
        + '\\"],\\"sort\\":\\"popular\\"}'
    )
    return (
        "<html><script>self.$R=self.$R||[];"
        f'_$HY.r["categories-page[0,{key}]"]=$R[11]=($R[12]=($R[2]=() => {{}})()).p;'
        '$R[20]={name:"Romance",slug:"romance"};'
        f"(($R[22]=(e, t) => {{}})($R[12],$R[30]={{results:$R[31]=[{items}],total:{total}}}),$R[12]);"
        "</script></html>"
    )


class _Result:
    def __init__(self, doc: RawDoc, verdict: Verdict) -> None:
        self.doc, self.verdict = doc, verdict

    @property
    def ok(self) -> bool:
        return self.verdict is Verdict.OK


class _Fetcher:
    """Serves canned bodies through the adapter's own classifier, as the real
    Fetcher does; a URL not listed answers with `missing_status`."""

    def __init__(self, pages: dict[str, str | RawDoc], missing_status: int = 404,
                 missing_body: bytes = b"") -> None:
        self.pages = pages
        self.missing_status, self.missing_body = missing_status, missing_body
        self.requested: list[str] = []
        self.verdicts: dict[str, int] = {}

    def get(self, url: str, classify=None) -> _Result:
        self.requested.append(url)
        page = self.pages.get(url)
        if page is None:
            doc = RawDoc(url=url, status=self.missing_status, headers={}, body=self.missing_body)
        elif isinstance(page, RawDoc):
            doc = RawDoc(url=page.url, status=page.status, headers=page.headers, body=page.body)
        else:
            doc = RawDoc(url=url, status=200, headers={"content-type": "text/html"},
                         body=page.encode())
        verdict = (classify or freedrama.classify)(doc)
        self.verdicts[str(verdict)] = self.verdicts.get(str(verdict), 0) + 1
        return _Result(doc, verdict)


class _Ctx:
    def __init__(self, fetcher, *, max_items: int = 0, known_ids: set[str] | None = None,
                 stale_order: dict[str, int] | None = None) -> None:
        self.fetcher = fetcher
        self.max_items = max_items
        self.watermark = None
        self.known_ids = None if known_ids is None else set(known_ids)
        self.stale_order = stale_order
        self.state: dict = {}
        self.marks: list[str] = []

    def set_watermark(self, value: str) -> None:
        self.marks.append(value)

    def progress(self, *a, **k) -> None:
        pass

    def cancelled(self) -> bool:
        return False


def _pages(provider: str, sizes: list[int], total: int, start: int = 1) -> dict[str, str]:
    module = {"blinkdrama": blinkdrama, "melolo": melolo}[provider]
    pages, n = {}, start
    for page, size in enumerate(sizes, start=1):
        pages[module.listing_url(page)] = _listing_html(provider, list(range(n, n + size)), total)
        n += size
    return pages


def test_full_walk_stops_at_the_short_page() -> None:
    fetcher = _Fetcher(_pages("melolo", [50, 50, 11], total=111))
    ctx = _Ctx(fetcher)
    refs = list(melolo.discover(ctx, Mode.FULL))
    assert [r.external_id for r in refs] == [_uuid(n) for n in range(1, 112)]
    assert refs[0].url == "https://freedrama.ai/en/show/t1-00000001/1"
    assert fetcher.requested == [melolo.listing_url(p) for p in (1, 2, 3)]
    assert ctx.state["catalogue_estimate"] == 111
    assert "listing_shortfall" not in ctx.state
    assert ctx.marks == [], "UUIDs have no order, so there is no watermark"


@pytest.mark.parametrize(
    ("spoil", "kept"),
    [
        # Row 50's id is not a UUID: dropped by the parser, still a row upstream.
        (lambda html: html.replace(f'id:"{_uuid(50)}"', 'id:"not-a-uuid"'), 49),
        # Row 50 repeats row 1: deduplicated, still a row upstream.
        (lambda html: html.replace(f'id:"{_uuid(50)}",slug:"t50",path:"/show/t50-{_uuid(50)[:8]}"',
                                   f'id:"{_uuid(1)}",slug:"t1",path:"/show/t1-{_uuid(1)[:8]}"'), 49),
    ],
    ids=["malformed", "duplicate"],
)
def test_a_full_upstream_page_with_a_dropped_row_still_continues(spoil, kept) -> None:
    pages = _pages("melolo", [50, 10], total=110)
    first = melolo.listing_url(1)
    pages[first] = spoil(pages[first])
    assert len(melolo.parse_listing(RawDoc(url=first, status=200, headers={},
                                           body=pages[first].encode()))) == kept
    fetcher = _Fetcher(pages)
    refs = list(melolo.discover(_Ctx(fetcher), Mode.FULL))
    assert fetcher.requested == [melolo.listing_url(1), melolo.listing_url(2)]
    assert len(refs) == kept + 10
    assert {r.external_id for r in refs} >= {_uuid(n) for n in range(51, 61)}


def test_full_walk_stops_at_total_without_asking_for_an_empty_page() -> None:
    fetcher = _Fetcher(_pages("melolo", [50, 50], total=100))
    assert len(list(melolo.discover(_Ctx(fetcher), Mode.FULL))) == 100
    assert fetcher.requested == [melolo.listing_url(1), melolo.listing_url(2)]


def test_an_empty_page_ends_the_walk_and_the_shortfall_is_recorded() -> None:
    pages = _pages("melolo", [50, 50, 0], total=150)
    ctx = _Ctx(_Fetcher(pages))
    assert len(list(melolo.discover(ctx, Mode.FULL))) == 100
    assert ctx.state["listing_shortfall"] == 50


def test_a_title_repeated_across_pages_is_handed_over_once() -> None:
    pages = _pages("melolo", [50], total=60)
    pages[melolo.listing_url(2)] = _listing_html("melolo", [50, 51, 52], total=60)
    refs = list(melolo.discover(_Ctx(_Fetcher(pages)), Mode.FULL))
    assert len(refs) == 52 == len({r.external_id for r in refs})


def test_full_walk_with_max_items_stops_fetching_pages_early() -> None:
    fetcher = _Fetcher(_pages("blinkdrama", [50, 50, 50, 50], total=9260))
    refs = list(blinkdrama.discover(_Ctx(fetcher, max_items=60), Mode.FULL))
    assert [r.external_id for r in refs] == [_uuid(n) for n in range(1, 61)]
    assert fetcher.requested == [blinkdrama.listing_url(1), blinkdrama.listing_url(2)]


def test_full_walk_ignores_known_ids() -> None:
    pages = _pages("melolo", [50, 5], total=55)
    ctx = _Ctx(_Fetcher(pages), known_ids={_uuid(n) for n in range(1, 56)})
    assert len(list(melolo.discover(ctx, Mode.FULL))) == 55


def test_incremental_walks_every_page_and_skips_known_ids() -> None:
    pages = _pages("melolo", [50, 50, 11], total=111)
    known = {_uuid(n) for n in range(1, 112)} - {_uuid(3), _uuid(70), _uuid(111)}
    fetcher = _Fetcher(pages)
    ctx = _Ctx(fetcher, known_ids=known)
    refs = list(melolo.discover(ctx, Mode.INCREMENTAL))
    assert [r.external_id for r in refs] == [_uuid(3), _uuid(70), _uuid(111)]
    assert ctx.state["skipped_known"] == len(known)
    assert len(fetcher.requested) == 3, "popularity order: nothing to stop early on"


def test_incremental_puts_new_titles_first_then_stale_longest_unseen_first() -> None:
    pages = _pages("melolo", [10], total=10)
    known = {_uuid(n) for n in range(1, 11)} - {_uuid(4), _uuid(8), _uuid(9)}
    ctx = _Ctx(_Fetcher(pages), known_ids=known,
               stale_order={_uuid(9): 0, _uuid(8): 1})
    refs = list(melolo.discover(ctx, Mode.INCREMENTAL))
    assert [r.external_id for r in refs] == [_uuid(4), _uuid(9), _uuid(8)]


def test_incremental_cap_counts_refs_handed_over_not_ids_skipped() -> None:
    pages = _pages("melolo", [50, 50, 11], total=111)
    known = {_uuid(n) for n in range(1, 112)} - {_uuid(3), _uuid(70), _uuid(111)}
    fetcher = _Fetcher(pages)
    refs = list(melolo.discover(_Ctx(fetcher, known_ids=known, max_items=2), Mode.INCREMENTAL))
    assert [r.external_id for r in refs] == [_uuid(3), _uuid(70)]
    assert len(fetcher.requested) == 3, "the cap must not cut the walk short"


def test_incremental_with_everything_known_hands_over_nothing() -> None:
    pages = _pages("melolo", [7], total=7)
    ctx = _Ctx(_Fetcher(pages), known_ids={_uuid(n) for n in range(1, 8)})
    assert list(melolo.discover(ctx, Mode.INCREMENTAL)) == []
    assert ctx.state["skipped_known"] == 7


def test_incremental_without_known_ids_treats_everything_as_new() -> None:
    ctx = _Ctx(_Fetcher(_pages("melolo", [7], total=7)))
    assert len(list(melolo.discover(ctx, Mode.INCREMENTAL))) == 7


def test_discovery_requests_only_listing_pages(fixture) -> None:
    pages = {melolo.listing_url(1): fixture("freedrama_melolo_listing_p19")}
    fetcher = _Fetcher(pages)
    # A real short page served as page 1 ends the walk at once.
    assert len(list(melolo.discover(_Ctx(fetcher), Mode.FULL))) == 11
    for url in fetcher.requested:
        path = url.removeprefix("https://freedrama.ai")
        assert not path.startswith(freedrama.FORBIDDEN_PATHS), url


@pytest.mark.parametrize("mode", [Mode.FULL, Mode.INCREMENTAL])
def test_an_unreadable_page_mid_walk_fails_rather_than_publishing_a_partial_catalogue(mode) -> None:
    pages = _pages("melolo", [50, 50, 11], total=111)
    del pages[melolo.listing_url(2)]
    with pytest.raises(freedrama.ListingUnavailable, match="page=2"):
        list(melolo.discover(_Ctx(_Fetcher(pages), known_ids=set()), mode))


@pytest.mark.parametrize("mode", [Mode.FULL, Mode.INCREMENTAL])
def test_a_challenged_walk_raises_instead_of_reporting_an_empty_catalogue(mode) -> None:
    fetcher = _Fetcher({}, missing_status=403, missing_body=CF_INTERSTITIAL)
    with pytest.raises(freedrama.ListingUnavailable, match="challenge"):
        list(melolo.discover(_Ctx(fetcher), mode))
    assert fetcher.requested == [melolo.listing_url(1)]


def test_an_empty_first_page_is_blind_not_an_empty_catalogue() -> None:
    pages = {melolo.listing_url(1): _listing_html("melolo", [], total=0)}
    with pytest.raises(freedrama.ListingUnavailable, match="listed no melolo titles"):
        list(melolo.discover(_Ctx(_Fetcher(pages)), Mode.INCREMENTAL))


def test_a_listing_page_for_another_provider_fails_the_walk() -> None:
    pages = _pages("melolo", [50, 50], total=111)
    pages[melolo.listing_url(2)] = _listing_html("blinkdrama", list(range(51, 101)), total=111)
    with pytest.raises(freedrama.ListingUnavailable, match="blinkdrama"):
        list(melolo.discover(_Ctx(_Fetcher(pages)), Mode.FULL))


# --- fetch_detail ------------------------------------------------------------


class _LandingFetcher(_Fetcher):
    """Every request lands on `landed` with the given body, as after a redirect."""

    def __init__(self, raw: RawDoc, landed: str) -> None:
        super().__init__({})
        self.raw, self.landed = raw, landed

    def get(self, url: str, classify=None) -> _Result:
        self.requested.append(url)
        doc = RawDoc(url=self.landed, status=200, headers=self.raw.headers, body=self.raw.body)
        return _Result(doc, (classify or freedrama.classify)(doc))


def _landing(raw: RawDoc, landed: str) -> _LandingFetcher:
    return _LandingFetcher(raw, landed)


def test_fetch_detail_uses_the_ref_url_or_the_slug_free_form(fixture) -> None:
    raw = fixture("freedrama_blinkdrama_detail")
    fetcher = _landing(raw, BLINK_URL)
    blinkdrama.fetch_detail(_Ctx(fetcher), Ref(external_id=BLINK_ID))
    blinkdrama.fetch_detail(_Ctx(fetcher), Ref(external_id=BLINK_ID, url=BLINK_URL))
    assert fetcher.requested == ["https://freedrama.ai/en/show/show-c53b8e59/1", BLINK_URL]


def test_fetch_detail_accepts_a_retitle_and_rejects_another_title(fixture) -> None:
    raw = fixture("freedrama_blinkdrama_detail")
    renamed = "https://freedrama.ai/en/show/a-new-slug-c53b8e59/1"
    assert blinkdrama.fetch_detail(_Ctx(_landing(raw, renamed)), Ref(external_id=BLINK_ID)).url == renamed
    with pytest.raises(freedrama.NoStructuredData, match="landed on"):
        blinkdrama.fetch_detail(_Ctx(_landing(raw, MELOLO_URL)), Ref(external_id=BLINK_ID))
    with pytest.raises(freedrama.NoStructuredData, match="landed on"):
        blinkdrama.fetch_detail(_Ctx(_landing(raw, "https://freedrama.ai/en")),
                                Ref(external_id=BLINK_ID))


def test_fetch_detail_rejects_another_title_sharing_the_id8(fixture) -> None:
    """The URL routes on the first eight hex digits only. A ref whose full UUID
    differs past them must not take this page's series as its own."""
    raw = fixture("freedrama_blinkdrama_detail")
    collision = BLINK_ID[:8] + "-0000-4000-8000-000000000000"
    assert collision != BLINK_ID and show_path(BLINK_URL)[2] == collision[:8]
    with pytest.raises(freedrama.IdentityMismatch, match=BLINK_ID):
        blinkdrama.fetch_detail(_Ctx(_landing(raw, BLINK_URL)),
                                Ref(external_id=collision, url=BLINK_URL))
    # Quarantined like any other unusable page.
    assert issubclass(freedrama.IdentityMismatch, freedrama.NoStructuredData)
    # The exact UUID is accepted.
    assert blinkdrama.fetch_detail(_Ctx(_landing(raw, BLINK_URL)),
                                   Ref(external_id=BLINK_ID, url=BLINK_URL)).url == BLINK_URL


def test_fetch_detail_raises_on_a_non_ok_answer(fixture) -> None:
    fetcher = _Fetcher({BLINK_URL: fixture("freedrama_detail_404")})
    with pytest.raises(freedrama.DetailUnavailable, match="not_found"):
        blinkdrama.fetch_detail(_Ctx(fetcher), Ref(external_id=BLINK_ID, url=BLINK_URL))


# --- end to end --------------------------------------------------------------


def test_end_to_end_sync_lands_the_title_and_quarantines_the_foreign_one(tmp_path, fixture) -> None:
    """Discovery -> detail fetch -> parse -> ingest, through the real job code.

    The listing names two titles; the second's watch page is a Melolo title,
    which the BlinkDrama adapter must quarantine rather than file under
    BlinkDrama.
    """
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from app.jobs.catalog import run_catalog_sync
    from app.jobs.context import RunContext
    from app.models import Base, Episode, ParseQuarantine, Title, TitleSource

    listing = (
        "<html><script>self.$R=self.$R||[];"
        '_$HY.r["categories-page[0,{\\"providers\\":[\\"blinkdrama\\"]}]"]'
        "=$R[11]=($R[12]=($R[2]=() => {})()).p;"
        "(($R[22]=(e, t) => {})($R[12],$R[30]={results:$R[31]=["
        f'{{id:"{BLINK_ID}",path:"/show/too-late-mafia-queen-i-paid-you-back-triple-c53b8e59",'
        f'title:"{BLINK_TITLE}",episodeCount:35,freeEpisodes:10}},'
        f'{{id:"{MELOLO_ID}",path:"/show/guarded-by-a-queen-2-05e6410b",title:"G",episodeCount:76}}'
        "],total:2}),$R[12]);</script></html>"
    )
    fetcher = _Fetcher({
        blinkdrama.listing_url(1): listing,
        BLINK_URL: fixture("freedrama_blinkdrama_detail"),
        MELOLO_URL: fixture("freedrama_melolo_detail"),
    })
    engine = create_engine(f"sqlite:///{tmp_path}/e2e.db", future=True)
    Base.metadata.create_all(engine)
    with Session(engine, future=True) as session:
        stats = run_catalog_sync(blinkdrama, session, RunContext(fetcher=fetcher), Mode.FULL)
        assert stats["created"] == 1 and stats["quarantined"] == 1

        links = {ts.external_id: ts for ts in session.scalars(select(TitleSource))}
        assert set(links) == {BLINK_ID}
        link = links[BLINK_ID]
        assert link.url == BLINK_URL
        assert link.lang == "en"
        assert link.poster_url == (
            f"https://cdn.freedrama.ai/public/series/{BLINK_ID}/poster/vertical.jpg"
        )
        title = session.get(Title, link.title_id)
        assert title.primary_title == BLINK_TITLE
        assert title.episode_count == 35
        episodes = session.scalars(select(Episode).where(Episode.title_id == link.title_id)).all()
        assert sorted(e.number for e in episodes) == list(range(1, 36))
        assert sum(1 for e in episodes if e.is_free) == 10

        quarantined = session.scalars(select(ParseQuarantine)).all()
        assert [q.external_id for q in quarantined] == [MELOLO_ID]
        assert quarantined[0].error.startswith("ProviderMismatch")
    assert not any(
        u.removeprefix("https://freedrama.ai").startswith(freedrama.FORBIDDEN_PATHS)
        for u in fetcher.requested
    )


# --- reparse -----------------------------------------------------------------


def test_reparse_skips_sibling_provider_pages_but_still_quarantines_real_failures(
    tmp_path, fixture
) -> None:
    """The archive is shared, and BlinkDrama and Melolo watch pages share one URL
    shape. Each reparse must skip the other's pages, not quarantine them, while a
    page naming no provider, or one no adapter covers, is still a failure."""
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from app.fetch.archive import Archive
    from app.jobs.reparse import run_reparse
    from app.models import Base, ParseQuarantine, TitleSource

    blink_doc = fixture("freedrama_blinkdrama_detail")
    melolo_doc = fixture("freedrama_melolo_detail")
    marker = b',provider:$R[54]={slug:"blinkdrama"'
    assert marker in blink_doc.body
    # Same title, renamed URLs so each is its own archive entry.
    unknown = RawDoc(url=blink_doc.url.replace("/1", "/2"), status=200, headers=blink_doc.headers,
                     body=blink_doc.body.replace(marker, b',provider:$R[54]={slug:"someoneelse"', 1))
    provider_less = RawDoc(url=blink_doc.url.replace("/1", "/3"), status=200, headers=blink_doc.headers,
                           body=blink_doc.body.replace(marker, b',provider:$R[54]={other:"x"', 1))

    archive = Archive(tmp_path / "archive")
    for doc in (blink_doc, melolo_doc, unknown, provider_less):
        archive.put(doc)

    # The live path is untouched: still strict on another provider's page.
    with pytest.raises(freedrama.ProviderMismatch, match="melolo"):
        blinkdrama.parse_detail(melolo_doc)
    assert blinkdrama.owns_detail(blink_doc) and not blinkdrama.owns_detail(melolo_doc)
    assert melolo.owns_detail(melolo_doc) and not melolo.owns_detail(blink_doc)

    engine = create_engine(f"sqlite:///{tmp_path}/reparse.db", future=True)
    Base.metadata.create_all(engine)
    with Session(engine, future=True) as session:
        stats = run_reparse(blinkdrama, session, archive)
        assert stats["details"] == 1
        assert stats["skipped"] == 1, "the Melolo page is skipped"
        assert stats["failed"] == 2, "unknown and provider-less pages still quarantine"
        errors = sorted(q.error for q in session.scalars(select(ParseQuarantine)))
        assert len(errors) == 2 and all(e.startswith("ProviderMismatch") for e in errors)
        assert not any("melolo" in e for e in errors)

        stats = run_reparse(melolo, session, archive)
        assert (stats["details"], stats["skipped"], stats["failed"]) == (1, 1, 2)
        links = {(ts.external_id) for ts in session.scalars(select(TitleSource))}
        assert links == {BLINK_ID, MELOLO_ID}


def test_sibling_providers_are_exactly_the_registered_freedrama_adapters() -> None:
    bound = {key for key in ADAPTERS if isinstance(getattr(load(key), "PROVIDER", None), freedrama.FreeDramaProvider)}
    assert bound == set(freedrama.SIBLING_PROVIDERS)
