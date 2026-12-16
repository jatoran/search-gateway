"""v2 structured fields: schema checks, the answer schema, quote verification, coercion, the schema.org shortcut,
long pages (chunks and rerank), model retries, and the extract and monitor endpoints with caching."""
import asyncio
import json
from datetime import datetime, timezone

import pytest

from gateway.v2 import fields
from gateway.v2.fields import (Haystack, SchemaError, answer_schema, check_schema, coerce, extract_fields,
                               from_structured, repair_json, split_chunks, to_date, to_number)
from gateway.v2.llm import LLMResult, parse_json_object, set_llm
from gateway.v2.settings import reset_settings
from v2_support import ARTICLE, CHALLENGE, H, LONG_MD, PRODUCT, FakeKeenable, FakeLLM, _extract, env  # noqa: F401

S, N, I, B = {"type": "string"}, {"type": "number"}, {"type": "integer"}, {"type": "boolean"}
D = {"type": "string", "format": "date"}
ANCHOR = datetime(2026, 8, 20, tzinfo=timezone.utc)


def obj(**props):
    return {"type": "object", "properties": props}


def arr(**props):
    return {"type": "array", "items": obj(**props)}


@pytest.fixture
def llm(monkeypatch):
    fake = FakeLLM()
    set_llm(fake)
    reset_settings()
    yield fake
    set_llm(None)
    reset_settings()


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ schema

def test_check_schema_accepts_and_counts_leaves():
    assert check_schema(obj(a=S, b=N, c={"type": ["integer", "null"]}, d=arr(x=S, y=B), e={"enum": ["x", "y"]})) == 6
    assert check_schema(obj(tags={"type": "array", "items": S})) == 1


@pytest.mark.parametrize("schema, message", [
    ({"type": "string"}, "object with properties"),
    (obj(), "object with properties"),
    (obj(**{"bad-name": S}), "identifiers"),
    (obj(_quote=S), "identifiers"),
    (obj(a={"type": "null"}), "unsupported type"),
    (obj(a={"type": "array"}), "items schema"),
    (obj(a=obj(b=obj(c=obj(d=S)))), "deeper than"),
    (obj(**{f"f{i}": S for i in range(61)}), "at most 60"),
    (obj(a={"type": "string", "minLength": "x"}), "invalid JSON Schema"),
])
def test_check_schema_rejects(schema, message):
    with pytest.raises(SchemaError, match=message):
        check_schema(schema)


def test_answer_schema_wraps_scalars_and_quotes_list_items():
    s = answer_schema(obj(amount={**N, "description": "total"}, kind={"enum": ["bond", "levy"]}, tags={"type": "array", "items": S},
                          rows=arr(name=S, meta=obj(x=I))))
    amount = s["properties"]["amount"]
    assert amount["required"] == ["value", "quote"] and amount["additionalProperties"] is False
    assert amount["properties"]["value"]["type"] == ["number", "null"] and amount["description"] == "total"
    assert s["properties"]["kind"]["properties"]["value"]["enum"] == ["bond", "levy", None]
    assert s["properties"]["tags"]["properties"]["value"]["type"] == ["array", "null"]
    row = s["properties"]["rows"]["items"]
    assert row["required"] == ["name", "meta", "_quote"] and row["properties"]["meta"]["type"] == ["object", "null"]
    assert s["required"] == ["amount", "kind", "tags", "rows"]


# ------------------------------------------------------------------ verification and coercion

def test_haystack_exact_normalized_near_verbatim_and_fabricated():
    hay = Haystack("The board voted **5-2** on Tuesday to place a $40 million [technology bond](https://x.test/b) "
                   "on the November ballot. Superintendent Jane Doe said the plan replaces devices.")
    assert hay.contains("voted 5-2 on Tuesday")
    assert hay.contains("place a $40 million technology bond")            # Markdown link text
    assert hay.contains("“Superintendent Jane Doe said”")                  # curly quotes, case
    assert hay.contains("the board voted 5-2 Tuesday to place a $40 million")  # a dropped word
    assert not hay.contains("Superintendent John Smith said the plan")
    assert not hay.contains("Jane Doe resigned")                          # short and not on the page
    assert not hay.contains("")


def test_ampersand_is_and_and_plurals_match_either_ending():
    # f26: one shop's "Lockable Wheels & Handle" and another's "Device slots | 36".
    hay = Haystack("Norden CUBE Desk\n\nLockable Wheels & Handle\n\nR&D center in Aurora")
    assert hay.contains("Lockable wheels and handle") and hay.contains("Lockable Wheels & Handle")
    assert hay.contains("R&D center") and not hay.contains("Lockable wheels or handle")
    assert fields._words_in_quote("36 devices", "Device slots | 36")
    assert fields._words_in_quote("two boxes", "one box or two")
    assert fields._words_in_quote("charging cable", "Charging cables included")
    assert not fields._words_in_quote("36 devices", "Shelf slots | 36")


def test_haystack_accepts_stitched_listing_cards_but_not_scattered_numbers():
    card = ('- [![Modular Classroom Storage Cabinet - 3 side-by-side modules with 9 large bins](https://shop.test/m.jpg '
            '"Modular Classroom Storage Cabinet")](https://shop.test/modular-cabinet-9-large)\n\n'
            '  [Modular Classroom Storage Cabinet - 3 side-by-s...](https://shop.test/modular-cabinet-9-large)\n\n'
            '  $834.99\n\n  In stock\n\n  Add to Cart\n\n')
    hay = Haystack(card + "Other text. " * 40 + "Order 7 units by Friday. The board voted 5-2.")
    assert hay.contains("Modular Classroom Storage Cabinet - 3 side-by-side modules with 9 large bins $834.99 In stock")
    assert not hay.contains("Modular Classroom Storage Cabinet - 3 side-by-side modules with 9 large bins $899.99 In stock")
    assert hay.contains("Storage Cabinet - 3 side by side modules with 9 large bins")  # a re-spaced word
    assert not hay.contains("The board voted 7-0")                         # 7 and 0 are on the page, but not as a vote
    # Stitching stays within a window: the same tokens far apart are not one quote.
    far = Haystack("Cabinet with nine large bins and a steel frame. " + "filler words here " * 200 + "$834.99 In stock")
    assert not far.contains("Cabinet with nine large bins $834.99 In stock")


def test_a_stitch_does_not_borrow_words_the_quote_has_where_it_lands():
    # Power Technologies' release: "the partnership" ends a sentence 190 words above "This partnership is effective
    # immediately."; the claim "The partnership is effective immediately." took its first two words from there.
    text = ("Officials from both companies commented on the partnership:\n\n"
            + "“This partnership with MGT Educational represents a major opportunity for growth.” " * 12
            + "\n\n- **Exclusive Programs:** MGT’s reseller network will receive specialized training.\n\n"
            "This partnership is effective immediately.")
    hay = Haystack(text)
    assert hay.locate("The partnership is effective immediately.") == []
    assert hay.value_positions("The partnership is effective immediately.") == []
    (span,) = hay.locate("This partnership is effective immediately.")
    hay.attach_source(text)
    start, end = hay.passage(span)
    assert text[start:end] == "This partnership is effective immediately."
    # A stitch whose pieces are not continued where it lands still holds: a heading and a bullet below it.
    hay = Haystack("## Grant Elementary\n\nThe district will open bids in March.\n\n- Roof replacement and new HVAC")
    assert hay.contains("Grant Elementary Roof replacement and new HVAC")


def test_haystack_short_names_with_moved_symbols_and_line_breaks():
    # FrequentMiler writes "Carnival® Rewards Mastercard®"; models copy it with the marks on their own lines.
    hay = Haystack("Apply for the Carnival® Rewards Mastercard® today.\n\n**Hilton Honors** American Express Surpass®")
    assert hay.states("Carnival\n® Rewards Mastercard\n®") and hay.contains("Carnival Rewards Mastercard")
    assert hay.states("Hilton Honors American Express Surpass ®")
    assert not hay.states("Carnival Rewards Visa") and not hay.states("Rewards Carnival Mastercard")
    assert not hay.contains("Mastercard today Hilton Honors Platinum")
    # ™ and ℠ are not letters: NFKC alone would read "Easy™" as "easytm".
    hay = Haystack("**[Breeze Easy™ Visa® credit card](/Breeze/#Goto)** 40K Points [ⓘ $290 1st Yr Value Estimate](/x)\n\n"
                   "[U.S. Bank Cash+®](/USBCP/#Goto) [ⓘ $179 1st Yr Value Estimate](/x) Click to learn more "
                   "$200 Cash Back. We always present the best offer. $200 back after $1K spend in the first 90 days")
    assert hay.states("Breeze Easy\n™ Visa\n® credit card") and hay.states("Breeze Easy Visa credit card")
    # A long quote cut part-way through its last word still matches, unless the cut is inside a number.
    assert hay.contains("Breeze Easy Visa credit card 40K Points [ⓘ $290 1s")
    assert not hay.contains("Breeze Easy Visa credit card 40K Points [ⓘ $29")
    # Words the model added are skipped rather than sending the match to a later card.
    assert hay.contains("U.S. Bank Cash+ Visa Card $200 Cash Back. We always present the best offer. $200 back after "
                        "$1K spend in the first 90 days")
    assert not hay.contains("U.S. Bank Cash+ Visa Card $250 Cash Back. We always present the best offer. $200 back after "
                            "$1K spend in the first 90 days")


def test_number_in_quote():
    assert fields.number_in_quote(40000000, "place a $40 million technology bond")
    assert fields.number_in_quote(1299, "Price: $1,299.00")
    assert fields.number_in_quote(0.05, "rates rose 5% this year") and fields.number_in_quote(5, "rates rose 5%")
    assert fields.number_in_quote(12.5, "12.5 acres") and fields.number_in_quote(-3, "fell 3 points")
    assert fields.number_in_quote(45000000, "a $40 million bond") is False
    assert fields.number_in_quote(12, "all twelve schools") is None


def test_coercion():
    assert to_number("$40 million", False) == 40000000
    assert to_number("1,299.00", False) == 1299 and to_number("12.5", False) == 12.5
    assert to_number("Up to 80,000 points", True) == 80000 and to_number("5 minutes", True) == 5
    assert to_number(True, False) is None and to_number("none", False) is None
    assert coerce("yes", B, ANCHOR) == (True, None) and coerce("maybe", B, ANCHOR) == (None, "not_a_boolean")
    assert coerce("LEVY", {"enum": ["bond", "levy"]}, ANCHOR) == ("levy", None)
    assert coerce("tax", {"enum": ["bond", "levy"]}, ANCHOR) == (None, "not_in_enum")
    assert coerce("  Keller ISD ", S, ANCHOR) == ("Keller ISD", None)
    assert coerce("soon", D, ANCHOR) == (None, "not_a_date")


def test_dates_without_a_year_take_the_nearest_year():
    assert to_date("Sept. 1", ANCHOR, False) == "2026-09-01"
    assert to_date("Jan. 5", datetime(2026, 12, 20, tzinfo=timezone.utc), False) == "2027-01-05"
    assert to_date("December 28", datetime(2027, 1, 3, tzinfo=timezone.utc), False) == "2026-12-28"
    assert to_date("2026-11-03", ANCHOR, False) == "2026-11-03"
    assert to_date("2026-11-03T14:30:00Z", ANCHOR, True) == "2026-11-03T14:30:00Z"


def test_structured_shortcut_needs_every_field():
    structured = {"product": {"name": "Cart", "price": "1,299.00", "currency": "USD", "sku": "NWD30"}}
    got = from_structured(obj(price=N, sku=S, name=S), structured, ANCHOR)
    assert got["values"] == {"price": 1299, "sku": "NWD30", "name": "Cart"}
    assert got["evidence"]["price"] == {"quote": "1,299.00", "verified": True, "source": "structured_data"}
    assert from_structured(obj(price=N, warranty=S), structured, ANCHOR) is None
    assert from_structured(obj(price=N, rows=arr(a=S)), structured, ANCHOR) is None
    # A product whose JSON-LD lacks SKU and availability: the visible labels next to the H1 answer them.
    labelled = {"product": {"name": "Cart", "price": "748.99"}, "labels": {"h1": "Cart", "sku": "NWD30-B", "stock": "In stock"}}
    got = from_structured(obj(price=N, sku=S, availability=S, in_stock=B), labelled, ANCHOR)
    assert got["values"] == {"price": 748.99, "sku": "NWD30-B", "availability": "In stock", "in_stock": True}
    assert from_structured(obj(in_stock=B), {"product": {"availability": "OutOfStock"}}, ANCHOR)["values"] == {"in_stock": False}
    assert from_structured(obj(in_stock=B), {"labels": {"stock": "Call for pricing"}}, ANCHOR) is None


def test_repair_json_and_lenient_parse():
    cut = '{"rows": [{"name": "A", "_quote": "A row"}, {"name": "B", "_quote": "B r'
    assert repair_json(cut) == {"rows": [{"name": "A", "_quote": "A row"}]}
    assert repair_json('{"a": {"value": 12, "quote": "12 units"}, "b": {"value": "x') == {"a": {"value": 12, "quote": "12 units"}}
    assert repair_json("") is None
    assert parse_json_object('{"q": "line one\nline two"}') == {"q": "line one\nline two"}  # raw newline in a string
    assert parse_json_object('{"a": 1}\n\nNote: done') == {"a": 1}
    assert parse_json_object('{"a": ') is None


def test_split_chunks_aligns_to_paragraphs():
    text = "\n\n".join(["p" * 90] * 5)
    parts = split_chunks(text, 200)
    assert all(len(p) <= 200 for p in parts) and "".join(parts).count("p") == 450
    assert split_chunks("x" * 450, 200) == ["x" * 200, "x" * 200, "x" * 50]


def test_split_chunks_keeps_page_order_and_cuts_long_tables_between_rows_under_their_header():
    # FrequentMiler's offer tables are one paragraph each, far over a chunk: they were cut every 20,000 characters
    # mid-row, and the cut pieces came out ahead of the navigation paragraphs before them.
    intro = "Menu: guides, podcasts, about us."
    table = "\n".join(["| Card | Offer |", "| --- | --- |"] + [f"| Card {i:02d} | {i}0K points after a $4K spend |"
                                                               for i in range(40)])
    parts = split_chunks(intro + "\n\n" + table + "\n\nClosing words.", 400)
    assert parts[0].startswith(intro) and parts[-1].endswith("Closing words.")
    for p in parts[1:-1]:
        assert p.startswith("| Card | Offer |\n| --- | --- |\n| Card ")      # the header leads every continuation
    rows = [line for p in parts for line in p.split("\n") if line.startswith("| Card ") and "Offer" not in line]
    assert rows == [f"| Card {i:02d} | {i}0K points after a $4K spend |" for i in range(40)]   # whole, once, in order
    long_line = " ".join(f"word{i}" for i in range(100))
    cut = split_chunks(long_line, 120)
    assert " ".join(cut).split() == long_line.split() and all(len(c) <= 120 for c in cut)


# ------------------------------------------------------------------ extract_fields

BOND_TEXT = ("The Springfield school board voted 5-2 on Tuesday to place a $40 million technology bond on the November "
             "ballot.\n\nSuperintendent Jane Doe said the plan replaces devices purchased in 2019.\n\n"
             "A public hearing is set for Sept. 15 at the district office.")
BOND_SCHEMA = obj(district=S, amount=N, devices_year=I, hearing=D, superintendent=S, ceo=S, approved={**B}, votes_for=I)


def bond_answer(_msg=None):
    return {"district": {"value": "Springfield", "quote": "The Springfield school board voted 5-2"},
            "amount": {"value": "$40 million", "quote": "place a $40 million technology bond"},
            "devices_year": {"value": 2019, "quote": "devices purchased in 2019"},
            "hearing": {"value": "Sept. 15", "quote": "public hearing is set for Sept. 15"},
            "superintendent": {"value": "John Smith", "quote": "Superintendent John Smith said the plan"},
            "ceo": {"value": None, "quote": None},
            "approved": {"value": "maybe", "quote": "voted 5-2 on Tuesday"},
            "votes_for": {"value": 7, "quote": "The Springfield school board voted 5-2"}}


def test_extract_fields_verifies_quotes_and_coerces(llm):
    llm.fields_answer = bond_answer
    res = run(extract_fields(BOND_TEXT, url="https://news.test/a", title="Bond", structured={}, schema=BOND_SCHEMA,
                             instructions=None, anchor=ANCHOR))
    assert res.error is None and res.source == "model" and res.chunks == 1
    assert res.values == {"district": "Springfield", "amount": 40000000, "devices_year": 2019, "hearing": "2026-09-15",
                          "superintendent": None, "ceo": None, "approved": None, "votes_for": None}
    assert res.rejected == [{"path": "superintendent", "value": "John Smith", "reason": "quote_not_on_page",
                             "quote": "Superintendent John Smith said the plan"},
                            {"path": "votes_for", "value": 7, "reason": "value_not_in_quote",
                             "quote": "The Springfield school board voted 5-2"}]
    assert set(res.missing) == {"superintendent", "ceo", "approved", "votes_for"}
    assert "not_a_boolean:approved" in res.warnings
    start = BOND_TEXT.index("place a $40 million")
    assert res.evidence["amount"] == {"quote": "place a $40 million technology bond", "verified": True, "source": "page",
                                      "passage": "place a $40 million technology bond",
                                      "offsets": [start, start + 35], "exact": True}
    assert llm.calls == ["fields"]


def test_extract_fields_list_items_need_their_own_quotes(llm):
    schema = obj(members=arr(name=S, email=S))
    text = "Board\n\nJane Doe, President - doej@district.test\n\nAl Roe, Clerk - roea@district.test"
    llm.fields_answer = {"members": [
        {"name": "Jane Doe", "email": "doej@district.test", "_quote": "Jane Doe, President - doej@district.test"},
        {"name": "Al Roe", "email": "roea@district.test", "_quote": ""},
        {"name": "Kim Poe", "email": "poek@district.test", "_quote": "Kim Poe, Treasurer - poek@district.test"},
        {"name": None, "email": None, "_quote": "Board"}]}
    res = run(extract_fields(text, url="https://d.test/board", title=None, structured={}, schema=schema,
                             instructions=None, anchor=ANCHOR))
    assert res.values == {"members": [{"name": "Jane Doe", "email": "doej@district.test"}]}
    assert [r["reason"] for r in res.rejected] == ["quote_missing", "quote_not_on_page"]
    assert res.evidence["members[0]"]["quote"].startswith("Jane Doe")


def test_list_item_values_must_be_on_the_page(llm):
    schema = obj(products=arr(name=S, price=N, in_stock=B))
    text = ("Standing Desk 30\n\n$748.99\n\nIn stock\n\nLug Cart\n\n$245.99\n\nOut of stock\n\nFree shipping over $99")
    llm.fields_answer = {"products": [
        {"name": "Standing Desk 30", "price": 748.99, "in_stock": True, "_quote": "$748.99 In stock"},
        {"name": "Deluxe Lug Cart Pro", "price": 245.99, "in_stock": False, "_quote": "$245.99 Out of stock"},
        {"name": "Lug Cart", "price": 199.0, "in_stock": False, "_quote": "Lug Cart $245.99 Out of stock"},
        {"name": "Lug Cart", "price": 99, "in_stock": None, "_quote": "Lug Cart"}]}
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=schema, instructions=None))
    assert res.values["products"][:3] == [{"name": "Standing Desk 30", "price": 748.99, "in_stock": True},
                                          {"name": None, "price": 245.99, "in_stock": False},
                                          {"name": "Lug Cart", "price": None, "in_stock": False}]
    assert res.values["products"][3]["price"] == 99      # on the page, if not in the item's own quote
    assert [(r["path"], r["reason"]) for r in res.rejected] == [("products[1].name", "value_not_on_page"),
                                                              ("products[2].price", "value_not_on_page")]


def test_quotes_may_come_from_structured_data(llm):
    llm.fields_answer = {"warranty": {"value": "five year", "quote": "ships fully assembled with a five year warranty"},
                         "brand": {"value": "Northway", "quote": "Northway"}}
    structured = {"product": {"name": "Cart", "brand": "Northway"}}
    res = run(extract_fields("Built for classrooms, the cart ships fully assembled with a five year warranty.",
                             url="https://shop.test/c", title=None, structured=structured,
                             schema=obj(warranty=S, brand=S), instructions=None, anchor=ANCHOR))
    assert res.values == {"warranty": "five year", "brand": "Northway"} and not res.rejected


def test_structured_data_answers_without_a_model(llm):
    res = run(extract_fields("text", url="https://shop.test/c", title=None,
                             structured={"product": {"price": "19.99", "currency": "USD"}},
                             schema=obj(price=N, currency=S), instructions=None, anchor=ANCHOR))
    assert res.source == "structured_data" and res.values == {"price": 19.99, "currency": "USD"} and llm.calls == []


def test_unavailable_model_and_empty_text(llm, monkeypatch):
    res = run(extract_fields("", url="u", title=None, structured={}, schema=BOND_SCHEMA, instructions=None))
    assert res.error == "no_text" and res.source == "none"
    monkeypatch.setattr(llm, "available", lambda: False)
    res = run(extract_fields(BOND_TEXT, url="u", title=None, structured={}, schema=BOND_SCHEMA, instructions=None))
    assert res.error == "model_unavailable" and llm.calls == []


def test_retries_once_on_malformed_or_reasoning_exhausted_answers(llm, monkeypatch):
    answers = [LLMResult(False, error="unparseable_json:{\"district\": {\"val"), bond_answer()]
    thinking_seen = []
    real = llm.chat_structured

    async def scripted(model, messages, schema, *, name, purpose, max_output_tokens=4000, thinking=None):
        thinking_seen.append(thinking)
        llm.fields_answer = answers.pop(0)
        return await real(model, messages, schema, name=name, purpose=purpose, thinking=thinking)
    monkeypatch.setattr(llm, "chat_structured", scripted)
    res = run(extract_fields(BOND_TEXT, url="u", title=None, structured={}, schema=BOND_SCHEMA, instructions=None,
                             anchor=ANCHOR))
    assert res.values["amount"] == 40000000 and len(thinking_seen) == 2

    # Reasoning used the whole budget twice; the fallback model is asked the same way and fares no better.
    answers[:] = [LLMResult(False, error="truncated:")] * 4
    thinking_seen.clear()
    res = run(extract_fields(BOND_TEXT, url="u", title=None, structured={}, schema=BOND_SCHEMA, instructions=None))
    assert res.error == "model_failed" and not res.partial
    assert ("model_error:output_truncated_by_reasoning; fallback: output_truncated_by_reasoning" in res.warnings)
    assert thinking_seen == [None, {"effort": "low"}] * 2


def test_truncated_list_answer_is_repaired(llm):
    llm.fields_answer = LLMResult(False, error='truncated:{"members": [{"name": "Jane Doe", "email": null, '
                                                '"_quote": "Jane Doe, President"}, {"name": "Al R')
    res = run(extract_fields("Jane Doe, President\n\nAl Roe, Clerk", url="u", title=None, structured={},
                             schema=obj(members=arr(name=S, email=S)), instructions=None))
    assert res.values == {"members": [{"name": "Jane Doe", "email": None}]}
    assert "output_truncated_repaired" in res.warnings


def test_long_page_list_schema_reads_chunks_and_merges(llm, monkeypatch):
    monkeypatch.setenv("V2_FIELDS_MAX_INPUT_CHARS", "400")
    monkeypatch.setenv("V2_FIELDS_MAX_CHUNKS", "3")
    reset_settings()
    paras = [f"Item {i:02d} costs {i * 10} dollars and ships today from the warehouse in Ohio." for i in range(30)]
    text = "\n\n".join(paras)

    def answer(msg):
        rows = [{"name": f"Item {i:02d}", "price": i * 10, "_quote": f"Item {i:02d} costs {i * 10} dollars"}
                for i in range(30) if f"Item {i:02d} costs" in msg]
        return {"products": rows + rows[:1]}  # a duplicate inside the chunk is dropped by the merge
    llm.fields_answer = answer
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=obj(products=arr(name=S, price=N)),
                             instructions="every product", anchor=ANCHOR))
    names = [p["name"] for p in res.values["products"]]
    assert res.chunks == 3 and llm.calls.count("fields") == 3
    assert len(names) == len(set(names)) and names[0] == "Item 00"
    assert any(w.startswith("page_truncated:") for w in res.warnings)


def test_nullable_enum_keeps_one_null_and_urls_count_as_on_the_page(llm):
    s = answer_schema(obj(offers=arr(unit={"type": ["string", "null"], "enum": ["points", "usd", None]}, url=S)))
    assert s["properties"]["offers"]["items"]["properties"]["unit"]["enum"] == ["points", "usd", None]
    text = ("- [Sapphire Preferred](https://www.example.com/apply/sapphire?src=doc \"Apply\") 60,000 points\n\n"
            "- [Ink Business](/apply/ink) 90,000 points\n\nSee https://bank.example.org/offers/venture/ for terms.")
    llm.fields_answer = {"offers": [
        {"unit": "points", "url": "https://example.com/apply/sapphire?src=doc", "_quote": "Sapphire Preferred 60,000 points"},
        {"unit": "points", "url": "/apply/ink", "_quote": "Ink Business 90,000 points"},
        {"unit": "points", "url": "https://bank.example.org/offers/venture", "_quote": "Sapphire Preferred 60,000 points"},
        {"unit": "points", "url": "https://evil.example.net/apply/ink-fake", "_quote": "Ink Business 90,000 points"}]}
    res = run(extract_fields(text, url="https://www.example.com/best", title=None, structured={},
                             schema=obj(offers=arr(unit={"type": ["string", "null"], "enum": ["points", "usd", None]},
                                                   url=S)), instructions=None))
    urls = [o["url"] for o in res.values["offers"]]
    # The fourth item's invented URL is dropped, and what is left of it (an enum) is no item.
    assert urls == ["https://example.com/apply/sapphire?src=doc", "/apply/ink", "https://bank.example.org/offers/venture"]
    assert [r["reason"] for r in res.rejected] == ["item_not_supported"]


def test_offer_pages_links_with_spaces_null_text_and_repeated_entries(llm):
    # ThePointsGuy writes link targets with raw spaces; DoC lists each offer in its table of contents and again in
    # its own section with the spend terms.
    text = ("## Contents\n\n- [1.1 Chase Sapphire Preferred 60,000 Points](#csp)\n\n"
            "| [The Business Platinum Card® from American Express](https://thepointsguy.com/oc/7758?name=The Business "
            "Platinum Card® from American Express&pid=7758?tid=post) | 300,000 points |\n\n"
            "### Chase Sapphire Preferred 60,000 Points\n\nEarn 60,000 points after $4,000 spend in 3 months.")
    schema = obj(offers=arr(card=S, bonus=N, min_spend=N, window=S, url=S))
    llm.fields_answer = {"offers": [
        {"card": "Chase Sapphire Preferred", "bonus": 60000, "min_spend": None, "window": "null", "url": None,
         "_quote": "1.1 Chase Sapphire Preferred 60,000 Points"},
        {"card": "The Business Platinum Card® from American Express", "bonus": 300000, "min_spend": None, "window": "N/A",
         "url": "https://thepointsguy.com/oc/7758?name=The%20Business%20Platinum%20Card%C2%AE%20from%20American%20Express&pid=7758?tid=post",
         "_quote": "The Business Platinum Card® from American Express 300,000 points"},
        {"card": "Chase Sapphire Preferred", "bonus": 60000, "min_spend": 4000, "window": "3 months", "url": None,
         "_quote": "Earn 60,000 points after $4,000 spend in 3 months"}]}
    res = run(extract_fields(text, url="https://thepointsguy.com/x", title=None, structured={}, schema=schema,
                             instructions=None))
    offers = res.values["offers"]
    assert [o["card"] for o in offers] == ["The Business Platinum Card® from American Express", "Chase Sapphire Preferred"]
    assert offers[0]["url"].startswith("https://thepointsguy.com/oc/7758") and offers[0]["window"] is None
    assert offers[1] == {"card": "Chase Sapphire Preferred", "bonus": 60000, "min_spend": 4000, "window": "3 months",
                         "url": None}
    assert res.evidence["offers[1]"]["quote"].startswith("Earn 60,000")
    assert not res.rejected and "duplicates_merged:offers:1" in res.warnings


OFFER = arr(issuer=S, card=S, bonus=N, min_spend=N, window=S, fee=N, url=S)


def offers(text, items):
    """The offer schema answered with ``items`` (dicts with a _quote) from ``text``."""
    from gateway.v2.llm import get_llm
    get_llm().fields_answer = {"offers": items}
    return run(extract_fields(text, url="https://x.test/best", title=None, structured={}, schema=obj(offers=OFFER),
                              instructions=None))


def test_haystack_text_is_norm_and_knows_links_headings_and_rows():
    text = ("# Best offers\n\nIntro with https://bank.test/terms and [a link](/apply/a \"Apply\").\n\n"
            "## Chase\n\n### Sapphire\n\nEarn 60,000 points.\n\n"
            "| [Ink Cash](/CIC/#Goto) | $750 back | issued by Chase |\n| [Amex Gold](/Gold/#Goto) | 100K | Amex |\n\nEnd.")
    hay = Haystack(text)
    assert hay.text == fields.norm(text)
    assert [h.level for h in hay.headings] == [1, 2, 3] and len(hay.rows) == 2
    word = hay.tokens.index("ink")
    assert hay.url_positions["/cic"] == [hay.tokens.index("cash")]
    assert hay.url_positions["bank.test/terms"] == [hay.tokens.index("https")]
    assert hay._row(word) is hay.rows[0] and hay._row(hay.tokens.index("intro")) is None
    assert [h.level for h in hay._chain(hay.section(hay.tokens.index("earn")))] == [3, 2, 1]


def test_quotes_joined_from_one_rows_cells_and_quotes_starting_inside_a_link():
    row = ("| [United℠ Business Card](/UAbiz/#Goto) [ⓘ $739 1st Yr Value Estimate](/est/) 90K miles + 2,000 PQP "
           "after $5K spend in first 3 months. **$150 Annual Fee** Perks and more perks. Card Info: Visa issued by "
           "Chase. |\n| [Chase British Airways Visa Signature® Card](/BA/#Goto) Earn 90K Avios after $5K spend in "
           "the first 3 months. Card Info: Visa issued by Chase. |\n"
           "| [Southwest® Rapid Rewards® Premier Business Credit Card](/SWbiz/#Goto) 80K points after $3K spend. |")
    hay = Haystack(row)
    # Models join a row's cells with ";", in any order.
    assert hay.contains("United℠ Business Card; issued by Chase; 90K miles + 2,000 PQP after $5K spend in first 3 months")
    assert hay.contains("issued by Chase; Chase British Airways Visa Signature® Card; Earn 90K Avios after $5K spend")
    # Each piece must be exact, and all of them in one row.
    assert not hay.contains("United℠ Business Card; issued by Chase; 95K miles + 2,000 PQP after $5K spend")
    assert not hay.contains("Chase British Airways Visa Signature® Card; 80K points after $3K spend")
    # A quote that starts inside a link's text carries the link's target with it.
    assert hay.contains("United℠ Business Card](/UAbiz/#Goto) [ⓘ $739 1st Yr Value Estimate](/est/) 90K miles")
    # Scraps of two or three words from different places are no stitched quote.
    hay = Haystack("Marriott Bonvoy Gold Elite status and more perks for members. American Express Business Gold "
                   "Card [ⓘ $2385 1st Yr Value Estimate](/est/) As high as 200K points after spending.")
    assert not hay.contains("Marriott Bonvoy Brilliant American Express Card 200K Points")


def test_list_item_values_must_sit_beside_their_quote(llm):
    # DoC-style: one heading per offer. "6 months" is on the page, but in the next offer's block.
    text = ("## Offers\n\n### Bank of America Atmos Infinite\n\nEarn 100,000 points after $6,000 spend. "
            "[Read our review](https://doc.test/atmos)\n\n"
            "### Chase Sapphire Preferred\n\nEarn 60,000 points after $4,000 spend in 6 months. Annual fee is $95.\n\n"
            "### BofA Business Unlimited\n\n$500 Bonus. Requires $5,000 spend in 90 days.\n\n"
            "### BofA Business Travel\n\n$500 Bonus. No annual fee.")
    res = offers(text, [
        {"issuer": "Bank of America", "card": "Atmos Infinite", "bonus": 100000, "min_spend": 6000,
         "window": "6 months", "fee": 95, "url": "https://doc.test/atmos", "_quote": "Earn 100,000 points after $6,000 spend"},
        # A two-word quote that is in two blocks: the item is the block its name and terms are in.
        {"issuer": None, "card": "BofA Business Unlimited", "bonus": 500, "min_spend": 5000, "window": "90 days",
         "fee": None, "url": None, "_quote": "$500 Bonus"},
        {"issuer": None, "card": "BofA Business Travel", "bonus": 500, "min_spend": None, "window": None, "fee": 0,
         "url": None, "_quote": "$500 Bonus"}])
    atmos, unlimited, travel = res.values["offers"]
    assert atmos["window"] is None and atmos["fee"] is None and atmos["url"] == "https://doc.test/atmos"
    assert atmos["card"] == "Atmos Infinite" and atmos["min_spend"] == 6000
    assert unlimited["min_spend"] == 5000 and unlimited["window"] == "90 days"
    assert travel["fee"] == 0                       # "No annual fee" beside the quote states the zero
    assert sorted((r["path"], r["reason"]) for r in res.rejected) == [
        ("offers[0].fee", "value_not_near_quote"), ("offers[0].window", "value_not_near_quote")]
    # Each dropped field carries its item's quote and where the item is in ``values``.
    assert {(r["values_path"], r["quote"]) for r in res.rejected} == {("offers[0]", "Earn 100,000 points after $6,000 spend")}


def test_dates_written_in_iso_form_are_found_as_the_page_writes_them():
    hay = Haystack("Bid due date: Thursday, October 22, 2026, at 11:30 a.m. CDT. Addenda by 10/19/2026. "
                   "The board met Jan. 14 and on 3 March. Construction broke ground in October 2025 and runs to "
                   "Oct 15, 2026. Full PK-8 instruction in the 2028-29 school year; opening fall 2027. Budget $2,026 "
                   "for 2,029 units. Awarded 2025-03-12.")
    for value in ("2026-10-22", "2026-10-19", "2026-01-14", "2026-03-03", "2025-10", "2026-10", "2029", "2027-fall",
                  "2025-03-12", "2025-03"):
        assert hay.value_positions(value), value
    # Other dates, another year after the same day, numbers that are not years, and text that is not a date.
    for value in ("2026-10-23", "2025-10-22", "2026-11", "2030", "2026-spring", "2024-10-22"):
        assert hay.value_positions(value) == [], value
    assert hay.date_positions("October 22") is None and hay.date_positions("2026-13") is None
    assert Haystack("Bids due October 22, 2025.").value_positions("2026-10-22") == []
    assert Haystack("Due Oct. 22 at noon.").value_positions("2026-10-22")              # no year written: the day
    # An order of election's form (Northside ISD): "on the 3rd day of November, 2026".
    order = Haystack("The Election shall be held in the District on the 3rd day of November, 2026.")
    assert order.value_positions("2026-11-03") and order.value_positions("2026-11-04") == []


def test_a_name_in_a_list_sharing_its_last_words_is_on_the_page():
    hay = Haystack("Another part is the modernization of Early Education spaces at Grant, Roosevelt and Franklin "
                   "Elementary School. Washington and Lincoln Middle Schools get new roofs; Adams or Jefferson High.")
    for name in ("Grant Elementary School", "Roosevelt Elementary School", "Franklin Elementary School",
                 "Washington Middle School", "Lincoln Middle School", "Adams High"):
        assert hay.value_positions(name), name
    for name in ("Grant Middle School", "Early Education Elementary School", "Roosevelt High", "Madison Elementary School"):
        assert hay.value_positions(name) == [], name


def test_list_item_dates_in_iso_form_verify_and_stay_beside_their_quote(llm):
    from gateway.v2.llm import get_llm
    text = ("### 26-021 Office Standing Desks\n\nBid due date: Thursday, October 22, 2026, at 11:30 a.m.\n\n"
            "### 26-023 Multipurpose Paper\n\nBid due date: Tuesday, October 27, 2026.")
    get_llm().fields_answer = {"milestones": [
        {"project": "26-021 Office Standing Desks", "date": "2026-10-22", "_quote": "Bid due date: Thursday, October 22, 2026"},
        {"project": "26-023 Multipurpose Paper", "date": "2026-10-22", "_quote": "Bid due date: Tuesday, October 27, 2026"}]}
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=obj(milestones=arr(project=S, date=S)),
                             instructions=None))
    first, second = res.values["milestones"]
    assert first["date"] == "2026-10-22"
    assert second["date"] is None          # October 22 is on the page, but in the other bid's block
    assert [(r["path"], r["reason"]) for r in res.rejected] == [("milestones[1].date", "value_not_near_quote")]


def test_list_item_fields_get_the_passage_their_value_is_written_in(llm):
    # An app can keep a quote per field (amount, election date, status) and checks each: one quote per measure
    # does not hold a date written in the next sentence.
    from gateway.v2.fields import with_field_evidence
    text = ("Example County Board of Elections: Questions and Issues for the November 3, 2026 General Election\n\n"
            "Issue 4 Springfield City School District Bond Issue. Shall the Springfield City School District be "
            "authorized to issue bonds in the amount of $45,500,000 for new school buildings? The election is Nov. 3, "
            "2026, and the bonds would be repaid over 37 years.\n\n"
            "Issue 5 Shelby Local School District Tax Levy. An additional tax of 6.95 mills for current expenses. "
            "Approved by the board on August 4, 2026.")
    llm.fields_answer = {"bonds": [
        {"district_name": "Springfield City School District", "measure_id": "Issue 4", "amount": 45500000,
         "election_date": "2026-11-03", "approval_date": None, "status": "on_ballot",
         "_quote": "Shall the Springfield City School District be authorized to issue bonds in the amount of $45,500,000"},
        {"district_name": "Shelby Local School District", "measure_id": "Issue 5", "amount": None,
         "election_date": None, "approval_date": "2026-08-04", "status": "on_ballot",
         "_quote": "Shelby Local School District Tax Levy. An additional tax of 6.95 mills"}]}
    schema = obj(bonds=arr(district_name=S, measure_id=S, amount=N, election_date=S, approval_date=S,
                           status={"type": "string", "enum": ["on_ballot", "passed"]}))
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=schema, instructions=None,
                             anchor=ANCHOR))
    fe = res.field_evidence
    assert set(fe) == {"bonds[0].district_name", "bonds[0].measure_id", "bonds[0].amount", "bonds[0].election_date",
                       "bonds[0].status", "bonds[1].district_name", "bonds[1].measure_id", "bonds[1].approval_date",
                       "bonds[1].status"}
    for e in fe.values():
        start, end = e["offsets"]
        assert text[start:end] == e["passage"] == e["quote"]
    # The sentence the value is in, nearest the item's quote: the date of this measure, not the page heading's, and a
    # "Nov." that does not end the sentence.
    date = fe["bonds[0].election_date"]
    assert date["passage"] == "The election is Nov. 3, 2026, and the bonds would be repaid over 37 years."
    assert text[slice(*date["value_offsets"])] == "Nov."
    assert fe["bonds[0].measure_id"]["passage"] == "Issue 4 Springfield City School District Bond Issue."
    assert fe["bonds[1].approval_date"]["passage"] == "Approved by the board on August 4, 2026."
    # A number the item's quote states, and a judged value (an enum), rest on the item's own evidence.
    assert fe["bonds[0].amount"] == res.evidence["bonds[0]"] == fe["bonds[0].status"]
    # Given only to a caller asking for it.
    data = res.as_dict()
    assert "bonds[0].amount" not in with_field_evidence(data, False)["evidence"]
    assert "field_evidence" not in with_field_evidence(data, False)
    assert with_field_evidence(data, True)["evidence"]["bonds[1].approval_date"] == fe["bonds[1].approval_date"]


def test_a_top_level_text_value_must_be_stated_by_its_quote_or_beside_it(llm):
    # "OH" had come back quoted as "Hamilton County Board of Elections", "NC" as a date.
    text = ("Hamilton County Board of Elections\n\nQuestions and Issues, November 3, 2026 General Election\n\n"
            "Issue 3 State of Ohio Constitutional Amendment\n\nIssue 4 Cincinnati Public Schools Tax Levy, 7 mills.")
    llm.fields_answer = {"state": {"value": "OH", "quote": "Hamilton County Board of Elections"},
                         "county": {"value": "Hamilton County", "quote": "Hamilton County Board of Elections"},
                         "nation": {"value": "Ohio", "quote": "Issue 4 Cincinnati Public Schools Tax Levy"},
                         "issuer": {"value": "Cincinnati Public School", "quote": "Issue 4 Cincinnati Public Schools Tax Levy"}}
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=obj(state=S, county=S, nation=S, issuer=S),
                             instructions=None))
    # Stated by the quote (a plural ending aside), or on the page beside it ("State of Ohio" is the next line).
    assert res.values == {"state": None, "county": "Hamilton County", "nation": "Ohio",
                          "issuer": "Cincinnati Public School"}
    assert [(r["path"], r["reason"]) for r in res.rejected] == [("state", "value_not_on_page")]


def test_each_text_element_of_a_list_is_held_to_the_page(llm):
    # f27: one real quote for a whole list carried any claim the model wrote.
    text = ("Summit USB-C Standing Desk\n\nThe only desk with Smart-Lift USB-C charging.\n\n"
            "Industry-leading five year warranty on every desk.\n\n" + "Other text about classrooms. " * 120 +
            "\n\nSOC 2 certified security.\n\nShips in two weeks.")
    llm.fields_answer = {
        "claims": {"value": ["The only desk with Smart-Lift USB-C charging", "Industry-leading five-year warranty",
                             "SOC 2 certified security.", "Charges devices twice as fast as any competitor"],
                   "quote": "The only desk with Smart-Lift USB-C charging."},
        "segments": {"value": ["k12"], "quote": "Summit USB-C Standing Desk"}}
    schema = obj(claims={"type": "array", "items": S},
                 segments={"type": "array", "items": {"type": "string", "enum": ["k12", "higher_ed"]}})
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=schema, instructions=None))
    # Anywhere on the page, since one quote cannot sit beside every element (f28); an enum rests on the quote.
    assert res.values == {"claims": ["The only desk with Smart-Lift USB-C charging", "Industry-leading five-year warranty",
                                     "SOC 2 certified security."],
                          "segments": ["k12"]}
    assert [(r["path"], r["reason"]) for r in res.rejected] == [("claims[3]", "value_not_on_page")]
    # Every element dropped: no value.
    llm.fields_answer = {"claims": {"value": ["Charges devices twice as fast"], "quote": "Ships in two weeks."},
                         "segments": {"value": None, "quote": None}}
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=schema, instructions=None))
    assert res.values["claims"] == [] and "claims" in res.missing
    # A quote joining elements from several sections matches nowhere; each element is still checked on its own, and
    # the list's evidence is its first element (f30). An enum list still needs its quote.
    llm.fields_answer = {
        "claims": {"value": ["SOC 2 certified security.", "Ships in two weeks", "Ships overnight"],
                   "quote": "SOC 2 certified security.; Ships in two weeks; The only desk"},
        "segments": {"value": ["k12"], "quote": "Built for every classroom in the district"}}
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=schema, instructions=None))
    assert res.values == {"claims": ["SOC 2 certified security.", "Ships in two weeks"], "segments": []}
    assert [(r["path"], r["reason"]) for r in res.rejected] == [("claims[2]", "value_not_on_page"),
                                                              ("segments", "quote_not_on_page")]
    assert res.evidence["claims"]["quote"] == "SOC 2 certified security."
    assert res.evidence["claims"]["passage"] == "SOC 2 certified security."


def test_a_quote_that_is_only_an_address_the_page_links_to_verifies(llm):
    # f29: image_url quoted as the image's own address, which normalization had dropped.
    text = ("# GO2+ Case for Tablets\n\n![](https://www.lapcabby.com/uploads/go2-plus-tablets-01.jpg)\n\n"
            "[Request a quote](/contact?product=go2)\n\nCharges up to 10 USB devices.")
    hay = Haystack(text)
    assert hay.link_spans("https://www.lapcabby.com/uploads/go2-plus-tablets-01.jpg")
    assert hay.link_spans("![](https://www.lapcabby.com/uploads/go2-plus-tablets-01.jpg)")
    assert not hay.link_spans("https://www.lapcabby.com/uploads/other.jpg")
    assert not hay.link_spans("Charges up to 12 USB devices")          # words: matched as text, not as a link
    llm.fields_answer = {
        "image_url": {"value": "https://www.lapcabby.com/uploads/go2-plus-tablets-01.jpg",
                      "quote": "https://www.lapcabby.com/uploads/go2-plus-tablets-01.jpg"},
        "cta_url": {"value": "/contact?product=go2", "quote": "/contact?product=go2"},
        "photo": {"value": "https://www.lapcabby.com/uploads/other.jpg",
                  "quote": "https://www.lapcabby.com/uploads/other.jpg"}}
    res = run(extract_fields(text, url="https://www.lapcabby.com/en/go2", title=None, structured={},
                             schema=obj(image_url=S, cta_url=S, photo=S), instructions=None))
    assert res.values == {"image_url": "https://www.lapcabby.com/uploads/go2-plus-tablets-01.jpg",
                          "cta_url": "/contact?product=go2", "photo": None}
    assert [(r["path"], r["reason"]) for r in res.rejected] == [("photo", "quote_not_on_page")]


def test_four_evidence_defects(llm):
    # A: a quote ending inside an image link's target (its closing parenthesis cut).
    img = "https://deskworks.example/wp-content/uploads/2024/06/Flex20-ISO-Wall-Mount_doorclosed-600x600.png"
    page = (f"# Flex20 Bolt\n\n[![DeskWorks Flex20 desk station with laptops on shelves in 4 colors and "
            f"doors closed]({img})](https://deskworks.example/shop/flex20-bolt/)\n\nCharges 20 devices.")
    hay = Haystack(page)
    assert hay.contains("[![DeskWorks Flex20 desk station with laptops on shelves in 4 colors and doors "
                        f"closed]({img}")
    # B: a short quote joined from a menu's lines, leaving out the lines between.
    menu = ("- [Industries](/pages/industries)\n  - [Government](/pages/government)\n  - [Healthcare](/pages/healthcare)"
            "\n  - [Education](/pages/education)\n  - [Hospitality](/pages/hospitality)\n  - [Corporate](/pages/corporate)")
    hay = Haystack(menu + "\n\nGuardian 6 storage locker.")
    assert hay.locate("- [Government](/pages/government)\n  - [Healthcare](/pages/healthcare)\n  - [Corporate](/pages/corporate)")
    assert not hay.locate("- [Government](/pages/government)\n  - [Retail](/pages/retail)")
    # C: a quote written verbatim in the schema.org data, and near-verbatim in the content: its passage is the
    # content's, whole, and a match in the data gets no passage of the content.
    text = ("# Power Technologies Announces Partnership\n\nPublished: 2025-07-07\n\n*Power Technologies LLC*, a global "
            "leader in mobile power solutions, is proud to announce a partnership.")
    data = json.dumps({"description": "Power Technologies LLC, a global leader in mobile power solutions, is proud"})
    hay = Haystack(text, title="Power Technologies Announces Partnership | Power Technologies", data=data)
    hay.attach_source(text)
    q = "Power Technologies LLC, a global leader in mobile power solutions"
    spans = hay.locate(q)
    assert spans and all(s[0] >= hay.body_end for s in spans)              # found verbatim in the data only
    assert all(hay.passage(s) is None for s in spans)
    ev = fields._evidence(q, spans, hay)
    assert ev["passage"] == "*Power Technologies LLC*, a global leader in mobile power solutions," and ev["exact"]
    # D: a relative image URL copied as written, and its absolute form, both match the page's relative link.
    rel = "../../images-aver/products/e36cv/banner-prod-e36cv.png"
    page = f"# E36CV\n\n![e36cv]({rel})\n\nCharges 36 devices."
    llm.fields_answer = {"image_url": {"value": rel, "quote": f"![e36cv]({rel})"},
                         "photo": {"value": "https://www.averusa.com/images-aver/products/e36cv/banner-prod-e36cv.png",
                                   "quote": f"![e36cv]({rel})"}}
    res = run(extract_fields(page, url="https://shop.example.com/products/standing-desk/e36cv", title=None,
                             structured={}, schema=obj(image_url=S, photo=S), instructions=None))
    assert res.values == {"image_url": rel,
                          "photo": "https://www.averusa.com/images-aver/products/e36cv/banner-prod-e36cv.png"}, res.rejected


def test_each_kept_text_element_has_its_own_evidence_with_field_evidence(llm):
    text = "Summit desk\n\nSOC 2 certified security.\n\nShips in two weeks.\n\nLifetime warranty."
    llm.fields_answer = {"claims": {"value": ["Ships in two weeks", "Made of gold", "Lifetime warranty"],
                                    "quote": "Ships in two weeks."}}
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=obj(claims={"type": "array", "items": S}),
                             instructions=None))
    assert res.values["claims"] == ["Ships in two weeks", "Lifetime warranty"]
    assert res.field_evidence["claims[0]"]["passage"] == "Ships in two weeks."
    assert res.field_evidence["claims[1]"]["passage"] == "Lifetime warranty."      # indexes the returned list
    assert "claims[1]" not in res.evidence and res.evidence["claims"]["quote"] == "Ships in two weeks."


def test_an_enum_offering_unknown_is_always_answered_and_unknown_is_kept(llm):
    # record_kind came back null on 84 of 113 measures; each "unknown" was read as no value.
    from gateway.v2.fields import answer_schema, answered_enum
    kind = {"type": "string", "enum": ["ballot_question", "package", "unknown"]}
    assert answered_enum(kind) and not answered_enum({**kind, "type": ["string", "null"]})
    assert not answered_enum({"type": "string", "enum": ["AL", "AK"]})        # no fallback: may stay null
    item = answer_schema(obj(bonds=arr(name=S, kind=kind)))["properties"]["bonds"]["items"]["properties"]["kind"]
    assert item == {"type": "string", "enum": ["ballot_question", "package", "unknown"]}
    text = "Springfield Schools placed a $45 million bond on the ballot."
    llm.fields_answer = {"overall": {"value": "unknown", "quote": None}, "bonds": [
        {"name": "Springfield Schools", "kind": "unknown", "_quote": "Springfield Schools placed a $45 million bond"}]}
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=obj(overall=kind, bonds=arr(name=S, kind=kind)),
                             instructions=None))
    assert res.values == {"overall": "unknown", "bonds": [{"name": "Springfield Schools", "kind": "unknown"}]}


def test_a_day_written_without_its_year_is_in_the_year_nearest_the_page(llm):
    # Northside ISD's 2026 bond page: "the Nov. 3 ballot" came back 2020-11-03 and verified.
    from datetime import datetime, timezone
    from gateway.v2.fields import nearest_year
    page_date = datetime(2026, 10, 15, tzinfo=timezone.utc)
    hay = Haystack("The Board voted to place several bond packages on the Nov. 3 ballot.", anchor=page_date)
    assert hay.value_positions("2026-11-03") and hay.value_positions("2020-11-03") == []
    assert Haystack("on the Nov. 3 ballot").value_positions("2020-11-03")     # no page date: any year, as before
    assert Haystack("Held Nov. 3, 2020.", anchor=page_date).value_positions("2020-11-03")   # its year written
    assert nearest_year(1, 5, page_date) == 2027 and nearest_year(2, 29, datetime(2027, 12, 1, tzinfo=timezone.utc)) == 2028
    llm.fields_answer = {"bonds": [{"name": "Northside ISD", "date": "2020-11-03",
                                    "_quote": "Northside ISD placed several bond packages on the Nov. 3 ballot."}]}
    res = run(extract_fields("Northside ISD placed several bond packages on the Nov. 3 ballot.", url="u", title=None,
                             structured={}, schema=obj(bonds=arr(name=S, date=S)), instructions=None, anchor=page_date))
    assert res.values["bonds"] == [{"name": "Northside ISD", "date": "2026-11-03"}]
    assert "date_year_from_page:bonds[0].date" in res.warnings


def test_every_written_form_of_a_value_counts_not_only_the_first_found():
    # A news page's structured data holds "2026-05-05" as written; the "May 5, 2026" beside the quote must count.
    hay = Haystack('PUBLISHED: May 5, 2026 at 10:29 PM EDT\n\nVoters rejected the levy.\n' + "x " * 300
                   + '{"datePublished": "2026-05-05T22:29:00-04:00"}')
    assert hay.value_positions("2026-05-05")[0] == 1
    # A plural word shared by a list names each item: "Propositions B, C, and D", "Questions 1 and 2".
    hay = Haystack("The three bond packages (Propositions B, C, and D) total $886 million. Questions 1 and 2 passed. "
                   + "y " * 300 + "Proposition B funds new schools.")
    assert hay.value_positions("Proposition C") and hay.value_positions("Question 2")
    assert hay.value_positions("Proposition B")[0] < 10                 # the list, not only the later section
    assert hay.value_positions("Proposition E") == [] and hay.value_positions("Question 3") == []


def test_a_one_row_table_without_a_header_is_part_of_the_text_around_it(llm):
    # Santa Clara's measure list: each measure's letter in bold lines above a one-row table holding its question.
    text = ("**City of Morgan Hill**  \n**Measure A**  \n**City Treasurer Change**\n\n"
            "|  |  |  |\n| --- | --- | --- |\n| Shall the office of the City Treasurer be appointive? |  | **YES** **NO** |\n\n"
            "---\n\n**City of Gilroy**  \n**Measure B**  \n**Hotel Tax**\n\n"
            "|  |  |  |\n| --- | --- | --- |\n| Shall the City of Gilroy raise the hotel tax rate? |  | **YES** **NO** |")
    llm.fields_answer = {"measures": [
        {"letter": "Measure A", "agency": "City of Morgan Hill", "_quote": "Shall the office of the City Treasurer be appointive?"},
        {"letter": "Measure B", "agency": "City of Gilroy", "_quote": "Shall the City of Gilroy raise the hotel tax rate?"}]}
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=obj(measures=arr(letter=S, agency=S)),
                             instructions=None))
    assert res.values["measures"] == [{"letter": "Measure A", "agency": "City of Morgan Hill"},
                                      {"letter": "Measure B", "agency": "City of Gilroy"}]
    assert not res.rejected


def test_verified_quotes_return_the_passage_of_the_content_they_matched(llm):
    schema = obj(district=S, budget=N, released=S, heading=S, plan=S, projects=arr(name=S, school=S))
    text = ("# Capital Projects\n\nThe [Springfield School District](https://sd.test/about?x=1&y=2) approved a "
            "$1,250,000 budget for **2026-27**.\n\nReleased : Jun 12\n\n## Grant Elementary\n\n"
            "The district will open bids in March.\n\n- Roof replacement and new HVAC\n- Parking lot repaving")
    llm.fields_answer = {
        "district": {"value": "Springfield School District",
                     "quote": "The Springfield School District approved a $1,250,000 budget"},
        "budget": {"value": 1250000, "quote": "approved a $1,250,000 budget for 2026-27."},
        "released": {"value": "Jun 12", "quote": "Released: Jun 12"},
        "heading": {"value": "Capital Projects", "quote": "Capital Projects"},
        "plan": {"value": "March", "quote": "The district will open in March."},
        "projects": [{"name": "Roof replacement", "school": "Grant Elementary",
                      "_quote": "Grant Elementary; Roof replacement and new HVAC"}]}
    res = run(extract_fields(text, url="u", title="Capital Projects | Springfield", structured={}, schema=schema,
                             instructions=None, anchor=ANCHOR))
    ev = res.evidence
    assert set(ev) == {"district", "budget", "released", "heading", "plan", "projects[0]"}
    for e in ev.values():
        start, end = e["offsets"]
        assert text[start:end] == e["passage"]       # offsets index the content the result is read from
    # Verbatim after normalization: the passage is the content as written (link targets, emphasis, number commas).
    assert ev["district"]["passage"] == ("The [Springfield School District](https://sd.test/about?x=1&y=2) approved a "
                                         "$1,250,000 budget") and ev["district"]["exact"] is True
    assert ev["budget"]["passage"] == "approved a $1,250,000 budget for **2026-27**." and ev["budget"]["exact"] is True
    # Spaced differently: the same words in one run, so exact; the passage is what the content says.
    start = text.index("Released")
    assert ev["released"] == {"quote": "Released: Jun 12", "verified": True, "source": "page",
                              "passage": "Released : Jun 12", "offsets": [start, start + 17], "exact": True}
    # A word left out: verified near-verbatim, not exact.
    assert ev["plan"]["passage"] == "The district will open bids in March." and ev["plan"]["exact"] is False
    # The page title holds the words first, but the passage is the content's heading.
    assert ev["heading"]["passage"] == "Capital Projects" and ev["heading"]["offsets"][0] == 2
    # Stitched from a heading and a bullet: the passage runs from the one to the other.
    assert ev["projects[0]"]["passage"] == ("Grant Elementary\n\nThe district will open bids in March.\n\n"
                                            "- Roof replacement and new HVAC") and ev["projects[0]"]["exact"] is False


def test_short_quotes_are_whole_words_and_matches_begin_where_the_quote_does():
    hay = Haystack("Board of Education cabinet. Newark, CA 94560. Request for proposals: Office Standing Desks.\n\n"
                   "ifriend-referralThis is a friend-referral offer for members.")
    # "CA" is not in "Education" or "cabinet", only in the address; a plural ending is the same word.
    assert [hay.tokens[s] for s, _ in hay.locate("CA")] == ["ca"]
    assert hay.locate("ed") == [] and hay.contains("Office Standing Desk") and not hay.contains("Office Stand")
    assert hay.states("Standing Desks") and not hay.states("Educ")
    # A longer quote may begin where the page runs a label into the text; its first word is the page's.
    (span,) = hay.locate("This is a friend-referral offer")
    assert hay.tokens[span[0]] == "referralthis"
    # A near-verbatim walk does not begin at a lone first word far before the sentence it jumped to, and of two walks
    # ending at one place the one matching more of the quote is the match.
    text = ("Other Santa Monica projects were funded by the bond. " + "Filler words follow here. " * 10
            + "Other SMS projects include the Will Rogers building and the McKinley Elementary School building.")
    hay = Haystack(text)
    (span,) = hay.locate("Other SMS projects include the McKinley Elementary School building.")
    assert " ".join(hay.tokens[span[0]:span[0] + 3]) == "other sms projects" and span[0] > 40


def test_words_put_in_front_of_a_quote_are_skipped():
    # NJSDA's Garfield release: the headline follows a phone number, with no "The" anywhere before it; the model
    # quoted it as "The New Jersey ...", and the item was rejected whole.
    text = ("For Immediate Release Contact: Edye Maier (609) 858-2909\n\nNew Jersey Schools Development Authority "
            "Announces Award of Design-Build Contract for New School in Garfield\n\nTRENTON, NJ - The New Jersey "
            "Schools Development Authority (SDA) announced the award of a $69,500,000 design-build contract.")
    hay = Haystack(text)
    (span,) = hay.locate("The New Jersey Schools Development Authority Announces Award of Design-Build Contract for "
                         "New School in Garfield")
    assert hay.tokens[span[0]:span[0] + 2] == ["new", "jersey"] and hay.tokens[span[1]] == "garfield"
    # Not past what the 85% rule allows, and never past a number the page does not have.
    assert not hay.contains("Big News Today: New Jersey Schools Development Authority Announces Award")
    assert not hay.contains("2025 New Jersey Schools Development Authority Announces Award of Design-Build Contract")


def test_a_heading_quoted_with_a_bullet_takes_the_bullet_under_it():
    # adams12's bond preview: "Westlake Middle" ends the CTE list right above "General Renovations" and ends that
    # list too; the quote puts the heading first, so its Westlake is the one under it.
    text = ("**CTE Conversions**\n\n- Thornton Middle\n- Westlake Middle\n\n**General Renovations**\n\n"
            "- Horizon High\n- Leroy Elementary\n- Westlake Middle\n\n**New Roofing**\n\n- Stukey Elementary")
    hay = Haystack(text)
    hay.attach_source(text)
    (span,) = hay.locate("**General Renovations**\n\n- Westlake Middle")
    start, end = hay.passage(span)
    assert text[start:end] == "**General Renovations**\n\n- Horizon High\n- Leroy Elementary\n- Westlake Middle"
    # Pieces out of the page's order are still found when the page has them only that way.
    assert hay.locate("Stukey Elementary\n**New Roofing**")


def test_passages_align_with_pieces_sent_with_gaps_and_overlaps():
    # A long page is sent in pieces (rerank keeps some passages; too many chunks keeps the first), and a chunk repeats
    # the last paragraph of the one before; the haystack is those pieces, the passage is in the whole content.
    paras = [f"Paragraph {i} says the bid for [project {i}](https://bids.test/p/{i}) opens on day {i}." for i in range(60)]
    text = "\n\n".join(paras)
    hay = Haystack("\n".join(["\n\n".join(paras[0:10]), "\n\n".join(paras[9:20]), "\n\n".join(paras[45:50])]),
                   title="Bids | Springfield")
    hay.attach_source(text)
    for i in (0, 3, 9, 15, 19, 45, 47, 49):
        spans = hay.locate(f"Paragraph {i} says the bid for project {i} opens on day {i}.", limit=5)
        assert len(spans) == (2 if i == 9 else 1)
        for span in spans:
            start, end = hay.passage(span)
            assert text[start:end] == paras[i], i
    assert hay.passage(hay.locate("Bids Springfield", limit=1)[0]) is None    # the title is not in the content
    assert Haystack("no source").passage((0, 1)) is None


def test_matrix_headers_footnotes_and_the_page_title_belong_to_their_rows(llm):
    from gateway.v2.llm import get_llm
    filler = "\n\n".join(f"Paragraph {i} about earning points on everyday purchases and travel." for i in range(30))
    text = ("Intro text.\n\n| Program | Amex Transfer Ratio | Chase Transfer Ratio |\n| --- | --- | --- |\n"
            "| Aer Lingus Avios | 1 to 1 | 1 to 1 |\n| Emirates Skywards | 5:4 | 1:1\\*\\* |\n\n"
            f"{filler}\n\n*\\*\\*Chase Sapphire Reserve transfers to Emirates at 4:3.*\n\n"
            "\\*\\*\\*Other note.")
    schema = obj(transfers=arr(from_program=S, partner=S, ratio=S, note=S))
    get_llm().fields_answer = {"transfers": [
        # The bank is only in the column header; the program in the title.
        {"from_program": "Chase", "partner": "Aer Lingus Avios", "ratio": "1 to 1", "note": None,
         "_quote": "Aer Lingus Avios | 1 to 1 | 1 to 1"},
        # The note is a footnote the row refers to with "**", 30 paragraphs below.
        {"from_program": "Chase", "partner": "Emirates Skywards", "ratio": "1:1",
         "note": "Chase Sapphire Reserve transfers to Emirates at 4:3.", "_quote": "Emirates Skywards | 5:4 | 1:1"},
        {"from_program": "Marriott Bonvoy", "partner": "Emirates Skywards", "ratio": "5:4",
         "note": "Other note.", "_quote": "Emirates Skywards | 5:4"}]}
    res = run(extract_fields(text, url="u", title="Transfer partners | Marriott Bonvoy", structured={}, schema=schema,
                             instructions=None))
    rows = res.values["transfers"]
    assert rows[0]["from_program"] == "Chase" and rows[1]["note"].startswith("Chase Sapphire Reserve")
    assert rows[2]["from_program"] == "Marriott Bonvoy"          # from the title
    assert rows[2]["note"] is None                               # "***" is not the marker this row uses
    assert [(r["path"], r["reason"]) for r in res.rejected] == [("transfers[2].note", "value_not_near_quote")]


def test_header_values_must_head_the_column_of_the_items_value_and_blank_headers_inherit(llm):
    from gateway.v2.llm import get_llm
    # ThePointsGuy's alternate template: a first table with the bank names, then each further row as a one-row
    # table under a blank header.
    text = ("## Airline transfer partners\n\n| Partner | Amex | Bilt | Chase |\n| --- | --- | --- | --- |\n"
            "| Aer Lingus | 1:1 |  | 1:1 |\n\nAdvertisement\n\n|  |  |  |  |\n| --- | --- | --- | --- |\n"
            "| Amtrak Guest Rewards |  | 2:1 |  |\n\n|  |  |  |  |\n| --- | --- | --- | --- |\n"
            "| Choice Privileges | 1:1 |  | 1:1.5 |\n")
    schema = obj(transfers=arr(from_program=S, partner=S, ratio=S))
    get_llm().fields_answer = {"transfers": [
        {"from_program": "Chase", "partner": "Aer Lingus", "ratio": "1:1", "_quote": "Aer Lingus | 1:1 |  | 1:1"},
        {"from_program": "Bilt", "partner": "Aer Lingus", "ratio": "1:1", "_quote": "Aer Lingus | 1:1 |  | 1:1"},
        {"from_program": "Bilt", "partner": "Amtrak Guest Rewards", "ratio": "2:1", "_quote": "Amtrak Guest Rewards |  | 2:1"},
        {"from_program": "Amex", "partner": "Amtrak Guest Rewards", "ratio": "2:1", "_quote": "Amtrak Guest Rewards |  | 2:1"},
        {"from_program": "Chase", "partner": "Choice Privileges", "ratio": "1:1.5", "_quote": "Choice Privileges | 1:1 |  | 1:1.5"},
        {"from_program": "Chase", "partner": "Choice Privileges", "ratio": "1:1", "_quote": "Choice Privileges | 1:1 |  | 1:1.5"}]}
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=schema, instructions=None))
    got = [(r["from_program"], r["partner"], r["ratio"]) for r in res.values["transfers"]]
    assert ("Chase", "Aer Lingus", "1:1") in got and ("Bilt", "Amtrak Guest Rewards", "2:1") in got
    assert ("Chase", "Choice Privileges", "1:1.5") in got
    assert sorted(r["path"] for r in res.rejected if r["reason"] == "value_not_in_its_column") == [
        "transfers[1].from_program", "transfers[3].from_program", "transfers[5].from_program"]


def test_a_quoted_list_heading_and_bullet_take_the_longest_continuation():
    bullets = "\n".join(f"- {p}" for p in ["Aeromexico Rewards", "Singapore Airlines KrisFlyer", "TAP Miles&Go",
                                           "Qatar Airways", "Turkish Airlines Miles&Smiles", "Virgin Red"])
    hay = Haystack(f"Most offer a 1:1 conversion ratio:\n\n{bullets}\n\nOther partners have higher rates.")
    assert hay.contains("most offer a 1:1 conversion ratio: - Turkish Airlines Miles&Smiles")
    assert not hay.contains("most offer a 1:1 conversion ratio: - Turkish Airlines Elite Smiles Club")
    # The list's lines followed by the sentence written above them: each line is a piece, in any order.
    assert hay.contains("Aeromexico Rewards\nSingapore Airlines KrisFlyer\nTAP Miles&Go\nQatar Airways\n"
                        "Turkish Airlines Miles&Smiles\nVirgin Red\nMost offer a 1:1 conversion ratio")
    assert not hay.contains("Aeromexico Rewards\nSingapore Airlines KrisFlyer\nMost offer a 2:1 conversion ratio")


def test_slash_joined_names_name_each_card(llm):
    text = ("### American Express Blue Business Cash/Plus $500/50,000 Points\n\n"
            "Blue Business Cash gets $500, Blue Business Plus gets 50,000 points after $5,000 spend.\n\n"
            "### Chase Ink\n\nEarn $750.")
    res = offers(text, [
        {"issuer": "American Express", "card": "Blue Business Plus", "bonus": 50000, "min_spend": 5000,
         "window": None, "fee": None, "url": None, "_quote": "Blue Business Plus gets 50,000 points after $5,000 spend"},
        {"issuer": "American Express", "card": "Blue Business Cash", "bonus": 500, "min_spend": None, "window": None,
         "fee": None, "url": None, "_quote": "$500/50,000 Points"}])
    assert [o["card"] for o in res.values["offers"]] == ["Blue Business Plus", "Blue Business Cash"]
    hay = Haystack(text)
    assert hay.value_positions("Blue Business Cash") and hay.value_positions("American Express Blue Business Plus")
    assert not hay.value_positions("Blue Business Gold")


def test_table_rows_are_one_entry_and_headings_apply_to_their_sections(llm):
    filler = " ".join(f"perk{i}" for i in range(200))
    text = ("## Chase\n\n"
            f"| [Ink Business Cash](/CIC/#Goto) | Earn $750 after $6k spend in 3 months. {filler} issued by Chase. |\n"
            f"| [Ink Business Unlimited](/CIBU/#Goto) | Earn $750 after $6k spend. {filler} |\n\n"
            "## Amex\n\nFor rates and fees of the Amex Gold Card, click [here](/rates/gold).")
    res = offers(text, [
        # The issuer is 200 words along the row: one row is one card, however long.
        {"issuer": "Chase", "card": "Ink Business Cash", "bonus": 750, "min_spend": 6000, "window": "3 months",
         "fee": None, "url": "/CIC/#Goto", "_quote": "Earn $750 after $6k spend in 3 months"},
        # The window is in the next row; the issuer is in the section's heading.
        {"issuer": "Chase", "card": "Ink Business Unlimited", "bonus": 750, "min_spend": 6000, "window": "3 months",
         "fee": None, "url": "/CIBU/#Goto", "_quote": "Ink Business Unlimited Earn $750 after $6k spend"},
        # A disclaimer quoted for a card whose name and issuer are not written there.
        {"issuer": "American Express", "card": "American Express Gold Card", "bonus": None, "min_spend": None,
         "window": None, "fee": None, "url": "/rates/gold", "_quote": "For rates and fees of the Amex Gold Card"}])
    cash, unlimited = res.values["offers"]
    assert cash["issuer"] == "Chase" and cash["window"] == "3 months"
    assert unlimited["issuer"] == "Chase" and unlimited["window"] is None
    reasons = sorted((r["path"], r["reason"]) for r in res.rejected)
    assert reasons == [("offers[1].window", "value_not_near_quote"), ("offers[2]", "item_not_supported")]


def test_list_pages_are_read_in_overlapping_chunks_and_cut_answers_are_split(llm, monkeypatch):
    monkeypatch.setenv("V2_FIELDS_LIST_CHUNK_CHARS", "3000")
    reset_settings()
    paras = [f"Card {i:02d} earns {1000 + i} points after the minimum spend in three months." for i in range(80)]
    text = "\n\n".join(paras)
    sent = []

    def answer(msg):
        page = msg.split("PAGE:\n", 1)[1]
        sent.append(len(page))
        if len(page) > 2500:   # a dense chunk: the answer is cut off at the output limit
            return LLMResult(False, error='truncated:{"cards": [{"name": "Card 00", "_quote": "Card 00 earns 1000 po')
        rows = [{"name": f"Card {i:02d}", "_quote": f"Card {i:02d} earns {1000 + i} points"}
                for i in range(80) if f"Card {i:02d} earns" in page]
        return {"cards": rows}
    llm.fields_answer = answer
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=obj(cards=arr(name=S)),
                             instructions=None, anchor=ANCHOR))
    names = [c["name"] for c in res.values["cards"]]
    assert names == [f"Card {i:02d}" for i in range(80)]           # every card, once, in page order
    assert any(w.startswith("output_split:") for w in res.warnings) and not res.rejected
    assert max(sent) <= 3000 + 1500 + 2 and res.chunks > 3


def test_unanswered_pieces_go_to_the_fallback_model_or_mark_the_answer_partial(llm, monkeypatch):
    monkeypatch.setenv("V2_FIELDS_LIST_CHUNK_CHARS", "3000")
    reset_settings()
    from gateway.v2.settings import get_settings
    primary, fallback = get_settings().fields_model, get_settings().fields_fallback_model
    paras = [f"Card {i:03d} earns {1000 + i} points after the minimum spend in three months." for i in range(120)]
    text = "\n\n".join(paras)
    llm.fields_answer = lambda msg: {"cards": [{"name": f"Card {i:03d}", "_quote": f"Card {i:03d} earns {1000 + i} points"}
                                               for i in range(120) if f"Card {i:03d} earns" in msg.split("PAGE:\n", 1)[1]]}
    real = llm.chat_structured
    down = {primary}

    async def provider_down(model, messages, schema, *, name, purpose, max_output_tokens=4000, thinking=None):
        if model in down and "Card 110 earns" in messages[-1]["content"]:
            llm.calls.append(purpose)
            return LLMResult(False, error="{'code': 'provider_error', 'message': 'Provider error after retries'}")
        return await real(model, messages, schema, name=name, purpose=purpose, thinking=thinking)
    monkeypatch.setattr(llm, "chat_structured", provider_down)

    def read():
        return run(extract_fields(text, url="u", title=None, structured={}, schema=obj(cards=arr(name=S)),
                                  instructions=None, anchor=ANCHOR))

    res = read()   # the fallback model answers the piece the primary's provider could not
    assert [c["name"] for c in res.values["cards"]] == [f"Card {i:03d}" for i in range(120)]
    assert not res.partial and "partial" not in res.as_dict() and res.chunks > 2
    assert f"fallback_model:{fallback}:1_of_1_answered" in res.warnings

    down.add(fallback)   # both down: the rest of the page is answered, and the answer says it is incomplete
    res = read()
    names = [c["name"] for c in res.values["cards"]]
    assert res.partial and res.failed_chunks == 1 and res.error is None
    assert "Card 000" in names and "Card 110" not in names
    assert res.as_dict()["partial"] is True and res.as_dict()["failed_chunks"] == 1
    assert any(w.startswith("partial:1_unanswered_0_cut_of_") for w in res.warnings)
    assert any(w.startswith("model_error:{'code': 'provider_error'") and "; fallback: " in w for w in res.warnings)


def test_a_piece_answered_from_memory_is_asked_of_the_other_model(llm, monkeypatch):
    from gateway.v2.settings import get_settings
    primary, other = get_settings().fields_model, get_settings().fields_fallback_model
    text = "\n\n".join(f"Card {i:02d} earns {1000 + i} points after the minimum spend." for i in range(8))
    real = llm.chat_structured
    invented = {"cards": [{"name": f"Famous Card {i}", "_quote": f"Famous Card {i} earns 60,000 points"} for i in range(6)]
                + [{"name": "Card 00", "_quote": "Card 00 earns 1000 points"}]}
    llm.fields_answer = lambda msg: {"cards": [{"name": f"Card {i:02d}", "_quote": f"Card {i:02d} earns {1000 + i} points"}
                                               for i in range(8)]}

    async def memory(model, messages, schema, *, name, purpose, max_output_tokens=4000, thinking=None):
        if model == primary:
            llm.calls.append(purpose)
            return LLMResult(True, invented)
        return await real(model, messages, schema, name=name, purpose=purpose, thinking=thinking)
    monkeypatch.setattr(llm, "chat_structured", memory)
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=obj(cards=arr(name=S)), instructions=None))
    assert [c["name"] for c in res.values["cards"]] == [f"Card {i:02d}" for i in range(8)] and not res.rejected
    assert f"unsupported_answer:piece_0:{primary}:6_of_7_items_not_on_page" in res.warnings
    assert f"unsupported_answer_replaced:piece_0:{other}:0_of_8" in res.warnings


def test_remembered_offers_from_a_piece_without_entries_never_displace_the_pages_own(llm, monkeypatch):
    # FrequentMiler's navigation and intro, a piece with no offers, came back as 36 remembered offers; one matched a
    # real offer further down field for field, and being first it displaced the page's own copy.
    monkeypatch.setenv("V2_FIELDS_LIST_CHUNK_CHARS", "3000")
    reset_settings()
    from gateway.v2.settings import get_settings
    primary, other = get_settings().fields_model, get_settings().fields_fallback_model
    intro = "\n\n".join(f"Menu link {i}: guides, podcasts, the team and how to contact us." for i in range(50))
    cards = "\n\n".join(f"Card {i:02d} earns {1000 + i} points after the minimum spend in three months." for i in range(30))
    text = intro + "\n\n" + cards
    remembered = [{"name": f"Famous Card {i}", "points": 60000, "_quote": f"Famous Card {i}: 60,000 points"}
                  for i in range(5)] + [{"name": "Card 05", "points": 1005, "_quote": "Card 05 is a perennial top pick"}]
    real = llm.chat_structured
    other_answers = {"down": False}

    def page_answer(page):
        return {"cards": [{"name": f"Card {i:02d}", "points": 1000 + i, "_quote": f"Card {i:02d} earns {1000 + i} points"}
                          for i in range(30) if f"Card {i:02d} earns" in page]}
    llm.fields_answer = lambda msg: page_answer(msg.split("PAGE:\n", 1)[1])

    async def remembering(model, messages, schema, *, name, purpose, max_output_tokens=4000, thinking=None):
        page = messages[-1]["content"].split("PAGE:\n", 1)[1]
        if "Card " not in page.replace("Menu link", ""):
            llm.calls.append(purpose)
            if model == primary:
                return LLMResult(True, {"cards": remembered})
            if other_answers["down"]:
                return LLMResult(False, error="{'code': 'provider_error'}")
            return LLMResult(True, {"cards": []})
        return await real(model, messages, schema, name=name, purpose=purpose, thinking=thinking)
    monkeypatch.setattr(llm, "chat_structured", remembering)

    def read():
        return run(extract_fields(text, url="u", title=None, structured={}, schema=obj(cards=arr(name=S, points=N)),
                                  instructions=None, anchor=ANCHOR))

    res = read()   # the other model rightly finds nothing in the piece, and its empty answer is the one kept
    assert [c["name"] for c in res.values["cards"]] == [f"Card {i:02d}" for i in range(30)] and not res.rejected
    assert f"unsupported_answer:piece_0:{primary}:6_of_6_items_not_on_page" in res.warnings
    assert f"unsupported_answer_replaced:piece_0:{other}:0_of_0" in res.warnings

    other_answers["down"] = True   # no second opinion: the remembered offers are rejected, the page's Card 05 kept
    res = read()
    assert [c["name"] for c in res.values["cards"]] == [f"Card {i:02d}" for i in range(30)]
    assert sorted(r["value"]["name"] for r in res.rejected) == [f"Famous Card {i}" for i in range(5)]
    assert f"unsupported_answer_kept:piece_0:{other}:no_answer" in res.warnings


def test_some_written_quotes_bring_in_the_other_models_answer(llm, monkeypatch):
    from gateway.v2.settings import get_settings
    primary = get_settings().fields_model
    text = "Transfer partners:\n\n" + "\n".join(f"- Partner {i} (1:1 ratio)." for i in range(8))
    real = llm.chat_structured
    copied = [{"name": f"Partner {i}", "_quote": f"Partner {i} (1:1 ratio)"} for i in range(6)]
    written = [{"name": f"Partner {i}", "_quote": f"Points transfer to Partner {i} at a 1:1 ratio."} for i in (6, 7)]
    llm.fields_answer = lambda msg: {"cards": [{"name": f"Partner {i}", "_quote": f"Partner {i} (1:1 ratio)"}
                                               for i in range(8)]}

    async def mixed(model, messages, schema, *, name, purpose, max_output_tokens=4000, thinking=None):
        if model == primary:
            llm.calls.append(purpose)
            return LLMResult(True, {"cards": copied + written})
        return await real(model, messages, schema, name=name, purpose=purpose, thinking=thinking)
    monkeypatch.setattr(llm, "chat_structured", mixed)
    res = run(extract_fields(text, url="u", title=None, structured={}, schema=obj(cards=arr(name=S)), instructions=None))
    assert sorted(c["name"] for c in res.values["cards"]) == [f"Partner {i}" for i in range(8)] and not res.rejected
    assert f"unsupported_items:piece_0:{primary}:2_of_8_items_not_on_page" in res.warnings


def test_answers_still_cut_off_after_splitting_make_the_result_partial(llm):
    llm.fields_answer = LLMResult(False, error='truncated:{"cards": [{"name": "Card 00", "_quote": "Card 00 earns"}, {"na')
    res = run(extract_fields("Card 00 earns 1000 points.", url="u", title=None, structured={},
                             schema=obj(cards=arr(name=S)), instructions=None))
    assert res.values["cards"] == [{"name": "Card 00"}] and res.partial and res.truncated_chunks == 1
    assert res.as_dict()["partial"] is True and res.as_dict()["truncated_chunks"] == 1
    assert llm.structured_max_tokens[-1] == 16000          # list schemas get the larger answer cap


def test_provider_errors_do_not_open_the_gateway_circuit(monkeypatch):
    import httpx
    from gateway.v2.llm import LLMClient
    monkeypatch.setenv("GENERATIVE_GATEWAY_URL", "http://llm.test")
    reset_settings()
    replies = {"provider": httpx.Response(502, json={"error": {"code": "provider_error", "message": "upstream 502"}}),
               "gateway": httpx.Response(503, text="Service Unavailable")}
    kind = {"now": "provider"}

    class Http:
        async def post(self, *a, **kw):
            return replies[kind["now"]]
    client = LLMClient()
    monkeypatch.setattr(client, "_http", lambda: Http())
    for _ in range(8):
        res = run(client.chat_structured("m", [], obj(a=S), name="x", purpose="fields"))
        assert not res.ok and res.error != "llm_circuit_open"
    assert client.available()
    kind["now"] = "gateway"   # the LLM gateway itself failing does open it
    for _ in range(5):
        run(client.chat_structured("m", [], obj(a=S), name="x", purpose="fields"))
    assert not client.available()
    assert run(client.chat_structured("m", [], obj(a=S), name="x", purpose="fields")).error == "llm_circuit_open"


def test_model_calls_are_billed_to_the_calling_client():
    from gateway.v2 import llm as llm_mod, ops
    assert llm_mod.project_id() == "search-gateway"
    with ops.request_scope(None, "card-offers"):
        assert llm_mod.project_id() == "search-gateway:card-offers"
    assert llm_mod.project_id() == "search-gateway"


def test_long_page_flat_schema_is_reranked(llm, monkeypatch):
    monkeypatch.setenv("V2_FIELDS_MAX_INPUT_CHARS", "400")
    reset_settings()
    paras = [f"Paragraph {i} is filler about the weather and the local sports teams this week." for i in range(12)]
    paras[7] = "The bond totals $40 million and goes to voters on Nov. 3, 2026."
    llm.rerank_order = [7, 2]
    llm.fields_answer = {"amount": {"value": 40000000, "quote": "The bond totals $40 million"}}
    res = run(extract_fields("\n\n".join(paras), url="u", title=None, structured={}, schema=obj(amount=N),
                             instructions=None, anchor=ANCHOR))
    assert res.values == {"amount": 40000000} and llm.calls == ["fields_rerank", "fields"]
    sent = llm.structured_messages[-1]
    assert "The bond totals $40 million" in sent and "[...]" in sent and "Paragraph 0 " not in sent
    assert any(w.startswith("long_page:") for w in res.warnings)

    llm.rerank_order = None
    llm.calls.clear()
    res = run(extract_fields("\n\n".join(paras), url="u", title=None, structured={}, schema=obj(amount=N),
                             instructions=None, anchor=ANCHOR))
    assert "rerank_unavailable:page_head_used" in res.warnings and res.values == {"amount": None}


# ------------------------------------------------------------------ endpoints

def test_extract_with_schema_caches_the_answer(env):
    url = "https://news.example.com/bond"
    env["fetcher"].pages[url] = (200, ARTICLE)
    env["llm"].fields_answer = {"amount": {"value": 40000000, "quote": "a $40 million technology bond"},
                                "vote": {"value": "5-2", "quote": "voted 5-2 on Tuesday"},
                                "chair": {"value": "Bob Ray", "quote": "Board chair Bob Ray said"}}
    schema = obj(amount=N, vote=S, chair=S)
    item = _extract(env, [url], schema=schema)["items"][0]
    data = item["data"]
    assert data["values"] == {"amount": 40000000, "vote": "5-2", "chair": None}
    assert data["missing"] == ["chair"] and data["rejected"][0]["path"] == "chair"
    assert data["cached"] is False and data["source"] == "model" and item["content"]
    assert data["fields_version"] == fields.FIELDS_VERSION
    assert env["llm"].calls.count("fields") == 1

    again = _extract(env, [url], schema=schema)["items"][0]
    assert again["cache"]["hit"] and again["data"]["cached"] is True and again["data"]["values"] == data["values"]
    assert again["data"]["fields_version"] == fields.FIELDS_VERSION
    assert env["llm"].calls.count("fields") == 1

    # Unchanged page refetched: the answer stays with the page. Other instructions are a new question.
    _extract(env, [url], schema=schema, max_age_s=0)
    assert env["llm"].calls.count("fields") == 1
    _extract(env, [url], schema=schema, instructions="Only the board vote")
    assert env["llm"].calls.count("fields") == 2


def test_extract_schema_from_structured_data_and_model_errors_not_cached(env):
    url = "https://shop.example.com/cart"
    env["fetcher"].pages[url] = (200, PRODUCT % "1299.00")
    item = _extract(env, [url], schema=obj(price=N, sku=S, currency=S))["items"][0]
    assert item["data"]["source"] == "structured_data"
    assert item["data"]["values"] == {"price": 1299, "sku": "NWD30", "currency": "USD"}
    assert "fields" not in env["llm"].calls

    env["llm"].fields_answer = LLMResult(False, error="llm_circuit_open")
    item = _extract(env, [url], schema=obj(warranty=S))["items"][0]
    assert item["data"]["error"] == "model_failed" and item["data"]["values"] == {}
    env["llm"].fields_answer = {"warranty": {"value": "five years", "quote": "with a five year warranty"}}
    item = _extract(env, [url], schema=obj(warranty=S))["items"][0]
    assert item["data"]["values"] == {"warranty": "five years"} and item["data"]["cached"] is False


def test_partial_answers_are_returned_but_not_cached_and_monitor_reads_them_as_unknown(env, monkeypatch):
    url = "https://news.example.com/bond"
    env["fetcher"].pages[url] = (200, ARTICLE)
    env["llm"].fields_answer = {"amount": {"value": 40000000, "quote": "a $40 million technology bond"},
                                "vote": {"value": "5-2", "quote": "voted 5-2 on Tuesday"}}
    real = fields.extract_fields

    async def one_piece_unanswered(*a, **kw):
        res = await real(*a, **kw)
        res.failed_chunks = 1
        return res
    monkeypatch.setattr(fields, "extract_fields", one_piece_unanswered)
    schema = obj(amount=N, vote=S)
    data = _extract(env, [url], schema=schema)["items"][0]["data"]
    assert data["partial"] is True and data["failed_chunks"] == 1 and data["values"]["amount"] == 40000000
    again = _extract(env, [url], schema=schema)["items"][0]["data"]
    assert again["cached"] is False and env["llm"].calls.count("fields") == 2

    r = env["client"].post("/v2/monitor", headers=H, json={"urls": [url], "max_age_s": 0, "schema": schema})
    item = r.json()["items"][0]
    assert item["state"] == "unknown" and item["change"] == "unknown"
    assert item["error"] == {"code": "fields_unavailable", "message": "partial: 1 piece(s) of the page unanswered, 0 cut off"}


def test_keenable_copy_answers_are_cached_by_the_text_they_were_read_from(env):
    # Keenable's copies are not kept in the page cache, but the gateway's answer for one is: an unchanged copy is
    # answered from it (no model call, the same values), a changed copy is read again.
    url = "https://www.blocked.example.com/cart"
    env["fetcher"].pages[url] = (403, CHALLENGE)
    keenable = env["fakes"]["keenable"] = FakeKeenable(fetch_content=LONG_MD)
    env["llm"].fields_answer = {"words": {"value": "plenty of words", "quote": "the page with plenty of words"}}
    schema = obj(words=S)
    first = _extract(env, [url], schema=schema)["items"][0]
    assert first["tier"] == "keenable_index" and first["data"]["cached"] is False
    second = _extract(env, [url], schema=schema)["items"][0]
    assert second["data"]["cached"] is True and second["data"]["values"] == first["data"]["values"]
    assert len(keenable.fetches) == 2 and env["llm"].calls.count("fields") == 1

    for _ in range(2):
        r = env["client"].post("/v2/monitor", headers=H, json={"urls": [url], "max_age_s": 0, "schema": schema})
        assert r.status_code == 200, r.text
    assert r.json()["items"][0]["change"] == "unchanged" and env["llm"].calls.count("fields") == 1

    keenable.fetch_content = LONG_MD + " A new sentence about plenty of words."
    third = _extract(env, [url], schema=schema)["items"][0]
    assert third["data"]["cached"] is False and env["llm"].calls.count("fields") == 2
    # Another schema is its own answer.
    _extract(env, [url], schema=obj(words=S, other=S))
    assert env["llm"].calls.count("fields") == 3


def test_invalid_schema_is_a_422(env):
    for schema in ({"type": "string"}, obj(a=obj(b=obj(c=obj(d=S)))), obj(a={"type": "array"})):
        r = env["client"].post("/v2/extract", headers=H, json={"urls": ["https://x.example.com/"], "schema": schema})
        assert r.status_code == 422, r.text
    r = env["client"].post("/v2/monitor", headers=H, json={"urls": ["https://x.example.com/"], "schema": {"type": "object"}})
    assert r.status_code == 422


def test_monitor_watches_schema_fields(env):
    url = "https://news.example.com/levy"
    state = {"html": ARTICLE}
    env["fetcher"].pages[url] = lambda: (200, state["html"])

    def answer(msg):
        amount = 45000000 if "$45 million" in msg else 40000000
        words = "$45 million" if amount == 45000000 else "$40 million"
        return {"amount": {"value": amount, "quote": f"a {words} technology bond"},
                "vote": {"value": "5-2", "quote": "voted 5-2"}}
    env["llm"].fields_answer = answer
    schema = obj(amount=N, vote=S)

    def mon():
        r = env["client"].post("/v2/monitor", headers=H, json={"urls": [url], "max_age_s": 0, "schema": schema})
        assert r.status_code == 200, r.text
        return r.json()["items"][0]

    first = mon()
    assert first["change"] == "new" and first["fields"] == {"kind": "schema", "amount": 40000000, "vote": "5-2"}
    assert first["evidence"]["amount"]["quote"] == "a $40 million technology bond"
    assert mon()["change"] == "unchanged" and env["llm"].calls.count("fields") == 1

    state["html"] = ARTICLE.replace("$40 million", "$45 million")
    changed = mon()
    assert changed["change"] == "changed" and changed["changed_fields"] == ["amount"]
    assert changed["previous"]["fields"]["amount"] == 40000000

    # The model is down: nothing was observed, so the stored state stays and the next good answer compares with it.
    state["html"] = ARTICLE.replace("$40 million", "$50 million")
    env["llm"].fields_answer = LLMResult(False, error="llm_circuit_open")
    down = mon()
    assert down["state"] == "unknown" and down["error"]["code"] == "fields_unavailable"
    assert down["previous"]["fields"]["amount"] == 45000000
    state["html"] = ARTICLE.replace("$40 million", "$45 million")
    env["llm"].fields_answer = answer
    assert mon()["change"] == "unchanged"


def test_monitor_names_a_change_that_follows_a_new_fields_version(env, monkeypatch):
    url = "https://news.example.com/bond"
    env["fetcher"].pages[url] = (200, ARTICLE)
    env["llm"].fields_answer = {"amount": {"value": 40000000, "quote": "a $40 million technology bond"},
                                "vote": {"value": None, "quote": None}}
    schema = obj(amount=N, vote=S)

    def mon():
        r = env["client"].post("/v2/monitor", headers=H, json={"urls": [url], "max_age_s": 0, "schema": schema})
        assert r.status_code == 200, r.text
        return r.json()

    old = fields.FIELDS_VERSION
    first = mon()["items"][0]
    assert first["change"] == "new" and first["fields_version"] == old and "fields_version_changed" not in first

    # New extraction rules read the unchanged page better: the change is reported, and named as following them.
    monkeypatch.setattr(fields, "FIELDS_VERSION", "f-next")
    env["llm"].fields_answer = {"amount": {"value": 40000000, "quote": "a $40 million technology bond"},
                                "vote": {"value": "5-2", "quote": "voted 5-2 on Tuesday"}}
    body = mon()
    reread = body["items"][0]
    assert reread["change"] == "changed" and reread["changed_fields"] == ["vote"]
    assert reread["fields_version"] == "f-next" and reread["fields_version_changed"] == {"from": old, "to": "f-next"}
    assert reread["previous"]["fields_version"] == old
    assert body["summary"]["changed_with_new_fields_version"] == 1

    again = mon()["items"][0]
    assert again["change"] == "unchanged" and "fields_version_changed" not in again
    assert env["llm"].calls.count("fields") == 2
