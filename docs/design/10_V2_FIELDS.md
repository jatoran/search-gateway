# v2 structured fields

A caller sends a JSON Schema with `/v2/extract` or `/v2/monitor` and gets those fields answered from each page, every value backed by a quote that the gateway checks against the page.
It replaces the extraction plumbing eight consumer apps built for themselves in the 2026-10-24 survey: their own prompt, model call, JSON parsing, retries, and no check that the answer came from the page.
Endpoints, authentication and budgets are those of [`07_V2_API.md`](07_V2_API.md).

## Request

```json
{
  "urls": ["https://fortworthreport.org/2026/10/23/whats-in-keller-isds-828m-bond-heres-what-voters-should-know"],
  "schema": {
    "type": "object",
    "properties": {
      "district": {"type": "string"},
      "total_amount": {"type": "number", "description": "total of all propositions in dollars"},
      "election_date": {"type": "string", "format": "date"},
      "raises_tax_rate": {"type": "boolean", "description": "whether the bond would raise the property tax rate"},
      "propositions": {"type": "array", "items": {"type": "object", "properties": {"letter": {"type": "string"}, "amount": {"type": "number"}}}}
    }
  },
  "instructions": "Only the bond on this November's ballot.",
  "schema_model": null
}
```

- **`schema`:** an object schema of at most 60 fields, at most three levels deep, in `string`, `number`, `integer`, `boolean`, `array` and `object` types.
  - `description`, `enum` and `format: date` or `date-time` are honoured; property names are identifiers.
  - Every field may come back `null` (not stated), except an enum that offers a fallback choice (`unknown`, `other`, `none`, `not_stated`, `unspecified`, `n/a`) and does not allow null: it is a judgement asked of every item, so it is always answered, its fallback when the page settles nothing (`f24`).
    The strict response schema alone enforces it: a prompt sentence saying so (`f24`) made the model drop Santa Clara County's three school parcel taxes on every run, and was removed in `f25`.
    One app's `record_kind` came back null on 84 of 113 measures before, its "unknown" answers read as no value.
  - Anything else (a non-object root, an array without `items`, an unsupported type, an invalid JSON Schema) is a `422`.
- **`instructions`** (up to 2,000 characters): what counts and what does not, for example "only the cards the article is about, not advertisements".
- **`schema_model`:** another chat model for this request; default `V2_FIELDS_MODEL`.
- **`field_evidence`:** also return each list item field's own evidence ([Field evidence](#field-evidence)); default `false`.
- **Writing a good schema:** name fields for what they mean and describe ambiguous ones.
  A bare `{district, total_amount, election_date}` sent to a news home page is answered from whichever story on it mentions a district, an amount and a date, because every value it found is on the page; a description ("the bond's total") or `instructions` keeps it to what the caller means.

## Response

Each `ok` item carries `data`:

```json
{
  "values": {"district": "Keller ISD", "total_amount": 828107815, "election_date": "2026-11-03", "raises_tax_rate": false,
             "propositions": [{"letter": "A", "amount": 756300000}, {"letter": "B", "amount": 28000000}]},
  "evidence": {"district": {"quote": "Keller ISD's $828 million bond", "verified": true, "source": "page",
                            "passage": "Keller ISD's $828 million bond", "offsets": [412, 442], "exact": true},
               "propositions[0]": {"quote": "Proposition A, $756.3 million", "verified": true, "source": "page",
                                   "passage": "Proposition A**, $756.3 million", "offsets": [1205, 1237], "exact": true}},
  "missing": [],
  "rejected": [{"path": "superintendent", "value": "John Smith", "reason": "quote_not_on_page", "quote": "..."}],
  "warnings": ["long_page:4_of_19_passages_used"],
  "source": "model",
  "model": "openrouter/google/gemini-2.5-flash-lite",
  "chunks": 1,
  "fields_version": "f32",
  "cached": false
}
```

| Key | Meaning |
|---|---|
| `values` | The schema's shape; a field the page does not state is `null`, a list it does not state is `[]` |
| `evidence` | The quote behind each value, by path (`amount`, `info.date`, `products[3]`); `source` is `page`, `page_title` or `structured_data`. A `page` quote also carries its [passage](#passages) of the content: `passage`, `offsets` and `exact`. With `field_evidence`, also each list item field (`products[3].price`), see [Field evidence](#field-evidence) |
| `missing` | Paths left `null` or empty, whether the page was silent or the value was rejected |
| `rejected` | Model values dropped for want of evidence: `quote_missing`, `quote_not_on_page`, `value_not_in_quote`, `value_not_on_page`, `value_not_near_quote`, `item_not_supported`; list paths index the model's answer, and a field dropped from a list item also carries the item's `quote` and `values_path`, where the item is in `values` (`null` when it was merged into a fuller item) |
| `warnings` | `not_a_number:<path>`, `not_a_date:<path>`, `not_in_enum:<path>`, `long_page:...`, `page_truncated:...`, `rerank_unavailable:page_head_used`, `output_split:<n>`, `output_truncated_repaired`, `duplicates_merged:<path>:<n>`, `fallback_model:<model>:<k>_of_<n>_answered`, `unsupported_answer:...`, `unsupported_answer_replaced:...`, `unsupported_answer_kept:...`, `unsupported_items:...`, `partial:<k>_of_<n>_pieces_unanswered`, `model_error:...` |
| `source` | `model`, `structured_data` (no model call) or `none` |
| `fields_version` | The [fields version](#fields-version) that produced the answer, cached or not |
| `cached` | Answered from the cache (the page's, or for a Keenable copy, the answer cache by its text) with no model call |
| `partial`, `failed_chunks`, `truncated_chunks` | Present only when some pieces of a long page went unanswered by both models (`failed_chunks`) or a list answer was still cut off at the output limit after splitting (`truncated_chunks`): `values` cover the rest of the page, so a missing entry may still be on it; the result is not cached |
| `error` | `model_unavailable`, `model_failed` or `no_text`: nothing was read, `values` is empty, and the result is not cached |

- Fields are answered from the content this request returns: the main article, the full page, a PDF's text, or a document's Markdown, as the item's `content_mode` says.
  Use `mode: "full"` when the fields may sit outside the main article.

### Passages

A verified quote is not always one passage of the content.
The model may drop or add a word, stitch one entry's pieces together ("Grant Elementary; Roof replacement and new HVAC" from a heading and a bullet below it), or write it with other spacing ("Released: Jun 12" for "Released\n:   Jun 12").
So each `page` quote also says where it was found:
- **`passage`:** the content's own text, from the first to the last word the quote matched, in whole whitespace-separated pieces (Markdown links, emphasis and punctuation as written).
  Cite this, not `quote`, when the citation must be text of the page.
- **`offsets`:** `[start, end]`, where `content[start:end] == passage`.
  They index the item's full `content`, before any `max_chars` cut, so a passage past the cut is still returned in full.
- **`exact`:** whether the quote's words are one run of the passage's words: the same passage written with other spacing, punctuation, case or Markdown.
  `false` means the quote was verified near-verbatim or stitched, and `passage` is the longer text it was found in.

A quote found only in the page title or in schema.org data has no passage, and neither does a structured-data answer.
A quote written exactly in the schema.org data is found there first; its passage is then looked for in the content, where the same words may be written with other punctuation or Markdown.
Before `f31` the data's words were aligned onto the content's, and such a quote got a passage missing its first words: Power Technologies' "*Power Technologies LLC*, a global leader in mobile power solutions," came back as "LLC*, a global leader ...", without the company name the value was.
On the 2,471 page quotes of the procurement and card-offer probes, 2,470 have a passage (the other is in the page title only) and 2,427 are `exact`.

### Field evidence

A list item has one quote, and the verifier checks that each of its other values is on the page beside it (in its table row, under its headings, or within 120 words in its section).
An app that keeps a quote per field needs more: one tracking ballot measures stores each field of a bond measure with its own excerpt, and checks that the amount's excerpt states the amount and the election date's states the date.
With `field_evidence: true` (`/v2/extract` and `/v2/monitor`), `evidence` also holds each kept field of each list item, by path (`bonds[0].amount`):
- **A value the verifier located** (a name, a number written outside the item's quote, a date) gets the passage it is written in: its table row, its heading, or its sentence, list item or paragraph (at most 400 characters either side of the value; a point after "Nov." or an initial does not end a sentence).
  `quote` and `passage` are that text, `exact` is `true`, and `value_offsets` is where in `content` the value is (a date's or number's first word).
  Where the value is written more than once beside the item, the place nearest the item's quote is used.
- **A value in the page title** gets `{"quote": <the title>, "source": "page_title"}`.
- **A value resting on the item's quote** (a number the quote states, an enum, a yes/no, a `format: date` value) gets the item's own evidence.
- **Each kept element of a list of text** (`claims[0]`, indexing the returned list) gets the passage it is written in (`f31`): the list's one `evidence` entry may quote elements that were dropped, or none of those kept.
  Like any quote's, it runs from the first to the last word matched, so an element stitched from a heading and a bullet below it gets the text between them too, with `exact: false`; an app checking an element's figures against its passage should take only `exact` ones as the element's own text.
  Before `f32` a stitch could borrow a claim's first words from a sentence far above it, which gave one claim a 1,209-character passage ([stitched](#verification)).

The answer is cached with its field evidence, so a request without the option is answered from the same cache entry and gets `evidence` without it.
Fields version `f21`.
- Attachments followed with `follow_attachments` get the same schema answered from their own text.
- A feed or sitemap (`content_mode: "xml"`) gets no `data`.

## How a page is answered

1. **Structured data first.**
   When every top-level field is a scalar whose name maps onto the page's structured data, the answer comes from it and no model is called.
   - Names: `price`, `currency`, `sku`, `brand`, `availability`, `stock`, `in_stock`, `product_name` (or `name` on a product page), `headline`, `author`, `event_name`, `start_date`, `end_date`, `location`.
   - Product values come from schema.org data, then from the visible SKU and stock labels beside the H1, which matched the rendered page on 47 of 47 products of one shop (E7).
   - `in_stock` (boolean) reads schema.org availability or the stock label ("InStock", "in stock", "sold out" ...).
2. **The model.**
   The page's text, its title, URL and structured data go to `V2_FIELDS_MODEL` under a strict response schema built from the caller's.
   - Each scalar becomes `{value, quote}`; each list item gets a `_quote`.
   - The prompt asks for values the page states, `null` otherwise, a yes/no field only when the page says so, plain numbers, ISO dates, and a year-less date copied as written.
3. **Long pages.**
   - A schema with a list reads the whole page, in paragraph-aligned chunks of `V2_FIELDS_LIST_CHUNK_CHARS` (20,000 characters, small enough that one chunk's items fit in one answer), `V2_FIELDS_CONCURRENCY` (4) at a time, up to `V2_FIELDS_MAX_CHUNKS` (60) chunks (`page_truncated:<n>_chunks_skipped` past the cap).
     Each chunk after the first repeats the previous chunk's last paragraph, so an item cut at a boundary is seen whole once; lists are merged without duplicates and scalars keep the first answer.
     Chunks keep page order, and a paragraph longer than a chunk (FrequentMiler's offer tables are single 100,000-character paragraphs) is cut between its lines, never inside a table row; a chunk that starts inside a table starts with the table's header and separator rows.
     Quotes are checked against the page itself when every chunk was sent, so a chunk's edges and repeats are never mistaken for page text, and against the passages sent when only some were.
     Of two copies of one list item, the one whose quote is on the page is kept: a chunk answered from memory repeats real offers word for word, and its copy must not displace the page's own (FrequentMiler lost real offers such as Capital One's Venture X that way).
     FrequentMiler's best-offers page is 530,000 characters in full mode, 27 chunks.
   - A schema without lists, on a page over `V2_FIELDS_MAX_INPUT_CHARS` (60,000 characters), sends the four passages a reranker (`V2_RERANK_MODEL`) ranks most relevant to the field names, descriptions and instructions (`long_page:<k>_of_<n>_passages_used`); without the reranker, the head of the page (`rerank_unavailable:page_head_used`).
4. **Recovery.**
   - List schemas get an answer cap of `V2_FIELDS_LIST_MAX_OUTPUT_TOKENS` (16,000): a 20,000-character chunk of DoC's offers page answers in about 4,500 tokens, and gpt-6-luna reasons by default, so at 6,000 it was cut off on 2 of 4 chunks.
   - A list answer cut off at the output limit is asked again as two halves of its chunk, up to three levels (`output_split:<n>`), so a dense chunk loses no items.
     One still cut off at the smallest split keeps its complete items and makes the result `partial` (`truncated_chunks`).
   - **Answers from memory:** a list answer most of whose items (half or more, of five or more) quote nothing on the page is asked once of the other model (the fallback model, or the default fields model when the caller chose the fallback), and the answer with more supported items is kept, or at equal support the one with fewer unsupported items (`unsupported_answer:piece_<n>:<model>:<k>_of_<m>_items_not_on_page`, then `unsupported_answer_replaced:...` or `unsupported_answer_kept:piece_<n>:<other model>:<k>_of_<m>` / `:no_answer`).
     On one FrequentMiler run a piece came back as 34 generic offers that exist nowhere on the page ("Chase Sapphire Preferred 60,000 points after spending $4,000"); on another, the piece holding only the page's navigation and introduction came back as 36 remembered offers, and the other model's empty answer is the right one.
   - **Written quotes:** when two or more and at least a fifth of a piece's items quote nothing on the page, the other model is asked too and its items are merged in first, so an item it quotes properly is the one kept (`unsupported_items:piece_<n>:<model>:<k>_of_<m>_items_not_on_page`).
     NerdWallet's Wells Fargo page lost JetBlue, Virgin Atlantic and Wyndham to quotes the model wrote ("Wells Fargo Rewards points transfer to JetBlue TrueBlue at a 1:1 ratio.") for bullets such as "JetBlue (1:1 ratio)".
   - Any other answer cut off at the output limit is repaired by closing it after its last complete object; a list loses its unfinished last item (`output_truncated_repaired`).
   - Malformed JSON is asked for once more.
   - A reasoning model that spent its whole budget before answering is asked once more with low reasoning effort.
   - A piece still unanswered (the model's provider failing, or the above exhausted) is asked once of `V2_FIELDS_FALLBACK_MODEL` (`gpt-6-luna`, also 87/87 below) through a different provider (`fallback_model:<model>:<k>_of_<n>_answered`).
     On FrequentMiler's 33-piece page, 3 to 5 pieces a run met `provider_error` 502s from the default model's provider.
   - A piece neither model answers leaves the result `partial` with `failed_chunks` set; the other pieces' values are kept.
     Only when no piece is answered is the result `model_failed`.
   - Upstream failures behind the LLM gateway (`provider_error`, `model_unavailable`, a 4xx about the request) do not count toward the v2 model circuit, which opens only when the LLM gateway itself fails (5 in a row, 60 s); before this, one provider's 502s opened it and failed the rest of the page with `llm_circuit_open`.
5. **Verification and coercion**, below.
6. **Caching.**
   A complete result is stored with the page under a key of schema, instructions, model, content mode and [fields version](#fields-version); a `partial` one is returned but not stored, so the next call reads the page again.
   It survives 304 revalidations and refetches with unchanged text and is dropped when the page changes ([page cache](07_V2_API.md#page-cache)), so an unchanged page never pays twice.
   A Keenable copy is not kept in the page cache, so its answer is stored on its own, keyed by a hash of the text, title and publication date it was read from: an unchanged copy gets the same answer (`cached: true`), never a model's second wording of it.

## Fields version

The fields version (`FIELDS_VERSION` in `fields.py`, `f32` as of 2026-10-26) names the gateway's extraction rules: the prompt, chunking, merging and verification.
- It changes with every change to those rules that can change an answer.
- It is part of each answer's cache key, so answers from an older version are never served: the first call after a change pays for one fresh answer per page and schema.
- It is reported in every result (`data.fields_version`), in `GET /v2/health` (`fields_version`), and on monitor observations, so a caller sees a change without being told.
  A caller comparing answers over time (its own store, or `/v2/monitor`) should read a difference that arrives with a new version as a possibly corrected reading of an unchanged page.
- Rule changes are batched into as few versions as practical, because each one re-reads every page every caller asks about.

## Verification

A value counts only if the page shows it.

- **Quotes** must occur in the text the model was given, or in the page's structured data, after normalizing case, whitespace, curly quotes, dashes, thousands separators, trademark signs (™ ℠ ® ©) and Markdown.
  - "&" is the word "and": a shop's "Lockable Wheels & Handle" was not on the page as "Lockable wheels and handle" before `f26`.
  - A link keeps its text and its title, and loses its URL; a listing's full product name is often only in the title of a link whose text is cut ("Secure Mobile 30-Device Prewired USB-C® Chromeb...").
  - A quote that starts inside a link's text ("Card](/WOHBiz/#Goto) 70K points") matches, because the stray target is dropped as on the page.
  - A quote that is only an address (a bare URL, or a link or image with no text of its own) matches where the page links to that address, absolute or relative (`f29`): an `image_url` quoted as the image's own address had no word left to match and was rejected though the page shows the image.
  - A quote that ends inside a link's target, its closing parenthesis cut ("[![DeskWorks Flex20 ... doors closed](https://deskworks.example/.../Flex20-ISO-Wall-Mount_doorclosed-600x600.png"), loses that target as a closed one does (`f31`).
  - **Verbatim** or **near-verbatim:** 85% of the quote's words in order, each within three words of the previous, which absorbs a dropped or added word.
    A word or two the model put in front of the quote is skipped when the match cannot begin there: NJSDA's Garfield release opens with the headline "New Jersey Schools Development Authority Announces Award ..." after a phone number, and the quote "The New Jersey Schools ..." had its item rejected whole (`f20`).
  - **Whole words:** a quote of fewer than four words matches whole words only, so "CA" is not found in "Education" or "cabinet" (Newark's bid page; before `f18` such a quote verified on any page), though a plural ending is the same word ("Charging Cart" for "Charging Carts").
    A longer quote may begin or end inside a word where the page runs words together ("ifriend-referralThis is a friend-referral offer", a label and the text after it), and so may a value of four words or more.
  - **Same words, symbols moved:** the quote's words adjacent and in order on the page, whatever stands between them, so "Carnival\n® Rewards Mastercard\n®" in an answer matches "Carnival® Rewards Mastercard®" on the page.
    This applies to short quotes and free-text values too, which near-verbatim matching (four words or more) does not cover.
  - **Cut-off quotes:** a quote of four words or more may end part-way through a word ("$179 1s" for "$179 1st"), never part-way through a number ("$17" is not "$179").
  - **Stitched:** a listing card keeps name, price and stock label in separate elements, and models quote them as one line ("Cart, Black $748.99 In stock").
    Up to three jumps forward within 200 words are allowed, each to a place where one of the next three quote words is followed by the word after it: the one whose run of quote words goes furthest, then the one skipping fewest, then the nearest.
    A list heading quoted with a bullet far below it ("1:1 conversion ratio: Turkish Airlines Miles&Smiles") lands on that bullet, not on "Singapore Airlines KrisFlyer, TAP Miles" a few bullets earlier.
    Words the model added ("U.S. Bank Cash+ Visa Card" for "U.S. Bank Cash+") are skipped rather than sending the match to a later card.
    A word counts only in a run of two or more matched in a row, so a lone number, where the match starts or found nearby, is not evidence.
    A match begins at its first such run: a lone first word ("and" 190 words before the sentence the walk jumped to) is not part of it, and of two walks ending at one place the one matching more of the quote is the match (`f18`; before, such a match, and its item's neighbourhood, began at the lone word).
    One run must carry at least 40% of the quote (three words at least): scraps such as "Marriott Bonvoy" + "American Express Card" + "200K Points" from different cards are no quote.
    A jump past the end of a sentence may not land where the page has the quote's word before the landing right before it, since the quote is then there and the earlier piece is borrowed (`f32`): the news claim "The partnership is effective immediately." took "the partnership" from a sentence 190 words above "This partnership is effective immediately.", passed with "The" for "This", and got a 1,209-character passage (Power Technologies' release).
    Within one sentence such a jump is a stretch the model left out ("include the [Will Rogers building and the] McKinley Elementary School building") and still holds.
    A match begun in a Markdown table row stays in that row.
  - **Joined quotes:** models join one entry's cells into a quote with ";", " | " or "..." ("United Business Card; issued by Chase; 90K miles after $5K spend").
    Each piece must be on the page, in any order, and all of them in one table row or, outside tables, within 200 words of each other in one section.
    A quote of fewer than four words is matched this way too (`f31`): ChargeTech's menu quoted as "- [Government](...)\n  - [Healthcare](...)\n  - [Corporate](...)", leaving out the two lines between, was rejected though each line is there.
    Each piece is taken at its nearest place on the side the quote puts it, or on the other side when the page has none there: "**General Renovations** - Westlake Middle" is the Westlake under that heading, not the one ending the CTE list just above it (adams12's bond preview, `f19`).
    Line breaks join pieces too, so a heading quoted with a bullet below it is matched this way.
  - **Every number in a quote must match exactly** (including mixed tokens such as `FY27` or `1:00PM`), however close the rest is, and a match may not begin or end inside a longer number ("1:1" is not in "1:1.5", "5 points" is not in "1.5 points").
    A jump fails when the words it skips hold a different number where the quote's next numbers are ("100K Points" where the quote says "150K Points", "after $2,500 spend" where it says "after $5K spend"), so a changed number is not found on a neighbouring card.
- **Number fields** must be stated in their own quote: as written, with a scale word ("$40 million" for 40000000), or as a percentage; otherwise `value_not_in_quote`.
  A quote without digits (a number in words) is accepted, and 0 is stated by "no", "none", "free", "zero", "waived" or "$0" ("No Annual Fee").
- **Text fields** (not an enum or a `format: date`) must be stated by their own quote, every word of the value in it (a plural ending aside), or written on the page beside the quote, as a list item's are; otherwise `value_not_on_page` or `value_not_near_quote` (`f22`).
  Each text element of a list of strings must be on the page, anywhere on it, or is dropped alone at its own path (`claims[2]`, `value_not_on_page`): one real quote for a whole list had carried any sentence the model wrote into it (`f27`).
  Anywhere, because one quote cannot sit beside every element of a list gathered from the whole page: `f27` also required the quote's neighbourhood and dropped features copied exactly ("SOC 2 certified security.", "Cable management tray"), which `f28` keeps.
  So a list of text does not need its own quote (`f30`): models join a list's elements into one quote from several sections ("Laptops; Shared Devices; ... Connect any device ..."), which matched nowhere and dropped every element though each was copied from the page (one product page lost five feature lists). When the list's quote is not on the page, each element is still checked, and the list's evidence is its first element where the page writes it. A list of enums or dates still rests on its quote.
  A plural ending is "-s" or "-es", both tried: before `f26` only "-es" was stripped from "devices", leaving "devic", so a shop's "36 devices" quoted as "Device slots | 36" was rejected, as were cables, phones and cases.
  Before, any real quote carried any text value: one run got `state: "OH"` quoted as "Hamilton County Board of Elections" and `"NC"` quoted as "Sep 02, 2026".
- **List items:** one quote cannot cover every field of an item, so each free-text value and each number not in the item's quote must be on the page beside the quote; a value that is nowhere becomes `null` (`value_not_on_page`), and one that is only elsewhere does too (`value_not_near_quote`).
  - A text value holding a date in ISO form (`2026-10-22`, `2025-10`, `2029`, `2026-fall`) is found wherever the page writes that date: "Thursday, October 22, 2026", "Oct. 22" (with no other year after it), "10/22/2026", "22 October", "the 22nd day of October, 2026" (an order of election, `f23`), "October 2025" or a day in it, "2028-29" for 2029, "fall 2026".
    Models asked for a date as the page writes it still write ISO: on CCSD15's bid page "Bid due date: Thursday, October 22, 2026" came back as "2026-10-22" 59 times out of 59, each rejected as `value_not_on_page` before (`f16`).
  - A day written without its year ("the Nov. 3 ballot") states that day in the year nearest the page's date (its published date, else when it was fetched), not in any year; a model's other year is corrected to that one, with the warning `date_year_from_page:<path>` (Northside ISD's 2026 page had verified "2020-11-03", `f24`).
  - Every form a value is written in counts: the literal text, a slash group, a date's written forms and the lists below are all looked for, so a news page's structured data holding "2026-05-05" no longer hides the "May 5, 2026" beside the quote (`f24`).
  - A name is on the page when the page lists it among others sharing its last words: "Grant, Roosevelt and Franklin Elementary School" states "Grant Elementary School", and "Washington and Lincoln Middle Schools" states "Lincoln Middle School" (SMMUSD's bond update, `f17`).
    It is also on the page when a list follows its first word in the plural: "Propositions B, C, and D" states "Proposition C", and "Questions 1 and 2" states "Question 2" (`f24`).
    A name the model composed in another order ("Samohi Exploration Building" for "Exploration Building ... at Samohi") is still not on the page.
  - **Beside the quote** means one of:
    - in the same Markdown table row, however long (FrequentMiler keeps one card per row, its issuer 200 words after its offer);
    - in that table's header row: a matrix of banks across and airlines down names each bank only in the header (ThePointsGuy's transfer-partner table: 139 values had been dropped, now 0).
      A value taken from the header must head a column in which the item's row holds one of the item's other values (its ratio); otherwise it is `value_not_in_its_column`, which caught 30 of 147 items crediting a ratio to a bank whose cell is blank.
      A table whose header row is empty takes the last real header with as many columns, as when a site renders each row of a matrix as its own table under a blank header;
    - in a footnote the quote's row or words refer to: Markdown conversion writes a literal asterisk as `\*`, so "AAdvantage®\*\*" points to the line "\*\*The offer ... does not apply", and the notes with the same marker on the lines right after it (Marriott writes two); † ‡ § work the same way;
    - in the page title, which states the page's subject for every entry ("... | Marriott Bonvoy" over its table of airlines);
    - in a heading over the quote ("## Chase" above the cards it names);
    - outside tables, within 120 words of the quote in the same section;
      a table of one row with words and no header row, its own or carried, counts as outside tables, because it lays out one entry rather than listing entries: Santa Clara County's measure list puts each measure's letter in bold lines above a one-row table holding its ballot question, and all 9 letters had been dropped (`f22`);
    - in the entry the item's own name starts once that name is verified, which runs to the next item's name, the next heading or 120 words.
      Comparison pages list each attribute under its own heading with the name as a label ("## Annual fee", "Atmos Ascent", "$95").
      A name inside a longer one ("Platinum" in "Business Platinum") does not start an entry.
  - **The item is the entry around its quote:** a short or boilerplate quote ("$500 Bonus", "No Welcome Offer Non-Affiliate ...") is found everywhere it occurs, and the item is anchored where the most of its values are.
    Values from another entry's block, such as DoC's "6 months" taken from the next card's section, are dropped.
  - An item whose names and numbers are all dropped is rejected whole (`item_not_supported`), since what is left (a link, an enum) came with a quote that does not state it: ThePointsGuy's "For rates and fees of the Amex Gold Card, click here".
  - **Slash-joined names** name each of their parts: DoC's heading "American Express Blue Business Cash/Plus" states both "Blue Business Cash" and "Blue Business Plus".
  - A URL counts as on the page when the page links to it, absolute or relative (`/apply/ink` matches `https://bank.com/apply/ink`), percent-encoded or not, query or not; link targets with raw spaces (ThePointsGuy's `/oc/7758?name=The Business Platinum Card®`) are read whole.
    A value relative to the page ("../../images-aver/products/e36cv/banner-prod-e36cv.png") is a URL too, and the page's relative links are also known resolved against its address, so the absolute form matches them (`f31`; before, AVer's image path copied as written was rejected as not on the page).
  - **Repeated entries are merged:** an item is dropped when another item agrees with every value it has and has more of them, or is the same item again (`duplicates_merged:<path>:<n>`).
    Pages list an entry in a table of contents, a summary table and its own section, and chunks overlap; on DoC's best-offers page the contents line "Bank of America Premium Rewards 60,000 Points" folds into the section that also gives the spend terms.
- **Text that means no value** ("null", "N/A", "none", "unknown") is read as `null`, not rejected.
  - Ask for values as the page writes them ("Amex", "90 days") and normalize them in the app: a value the model rewrote ("American Express", 3 months) is not on the page and is dropped. An `enum` is the exception, because its value is the caller's own vocabulary.
- **Coercion:**
  - Numbers from strings ("$1,299.00", "40 million", "80,000 points").
  - Booleans from yes/no words.
  - `enum` values matched case-insensitively.
  - Dates to ISO; a date without a year takes the year nearest the page's published date (or the fetch date), so "Jan. 5" on a December page is next year's.
  - A value that cannot be coerced becomes `null` with a warning.

## Monitoring

- `/v2/monitor` with a `schema` watches those fields: `fields` is `{"kind": "schema", ...values}`, `evidence` carries the quotes, and `changed_fields` names the fields whose values changed.
- The fingerprint is over the values, so a page whose text changed but whose answers did not is `unchanged`; the model runs once per content change, never on an unchanged page.
- When the fields cannot be read (model unavailable), or only part of the page was (`partial`), the observation is `unknown` with error `fields_unavailable` and the stored state is left alone, so an outage never reads as a change.
- Each observation stores its [fields version](#fields-version); a `changed` observation whose previous one had another version carries `fields_version_changed: {"from", "to"}`, because new rules can read an unchanged page differently.

## Model choice (2026-10-24)

Eight real pages with hand-labelled answers (bond article, card offers, an RFP notice, a hospital program, a board roster, a 31-page RFP PDF, a news home page that answers nothing, and a 48-product listing), 87 labelled values:

| Model | Correct | Hallucinated | Median latency | USD for 8 pages |
|---|---|---|---|---|
| `gemini-2.5-flash-lite` | 87/87 | 0 | 1.1 s | 0.0072 |
| `gpt-6-luna` | 87/87 | 0 | 4.6 s | 0.0089 |
| `deepseek-v4-flash` | 58/87 | 0 | 12.9 s | 0.0032 |
| `gpt-5-nano` | 36/87 | 0 | 28.3 s | 0.0157 |
| `qwen3.8-flash` | 18/87 | 0 | 94.4 s | 0.0273 |

- `gemini-2.5-flash-lite` is the default: as accurate as `gpt-6-luna`, four times faster, and about $0.0009 a page (from $0.0002 for a short notice to $0.0026 for the 48-product listing).
- The reasoning models failed by spending the whole output budget thinking (`gpt-5-nano`, `qwen3.8-flash`, which ignored a request for no reasoning) or by occasional malformed JSON (`deepseek-v4-flash`); the retries above now cover both.
- The first round scored `gemini-2.5-flash-lite` 84/87: one inferred "no" for a yes/no field the page never addressed (fixed in the prompt) and two of the 48 listing products not matching their labels, which the final round got right.
  `gpt-6-luna` lost 20 correct products to the strict verifier because it stitched card quotes, which led to stitched-quote matching.
- **Dense lists of measures (2026-10-26, `f25`):** on 17 pages of ballot measures, `gpt-6-luna` returned exactly the school measures of four county lists (Santa Clara 6, North Carolina 6, Cuyahoga 6, Kent 8), split Northside ISD's four propositions and assigned an unlabeled tally by the reported result.
  `gemini-2.5-flash-lite` dropped and restored Santa Clara's parcel taxes between runs, split Broward's one referendum into six items once, and counted a rejected levy's larger tally as its yes votes.
  `gpt-6-luna` cost $0.05 a pass against $0.04, at 5 to 28 s a page against about 2 s.
  Callers whose pages are dense lists pass `schema_model: "openrouter/openai/gpt-6-luna"`; the default stays for single-entry pages, where both score alike.
- **Verifier check, offline:** all 79 verified quotes still pass; the same quotes with one digit changed are rejected 73 of 74 times (the one pass is a price that is also on the page elsewhere), and sentences from other pages 66 of 66.
- **Verifier check on FrequentMiler's offers page** (530,000 characters, 389 offers, 2026-10-24): every accepted quote still passes; one digit changed in each is rejected 361 of 362 times (351 before the stitched-walk rules; the one pass, "$250 Amazon Gift Card", is on the page as an expired offer); 13 of 18 rejections were real names split by ™ or ® and now pass, and the other 5 are values not on the page ("HGTrav", a URL slug; "Qatar Infinite Card" for "Qatar Airways Privilege Club Infinite Card"; "75K" quoted for the page's "75,000").
- **Anchoring check on card-offer pages** (DoC, ThePointsGuy, FrequentMiler, values accepted before anchoring): 19 of 893 DoC values, 20 of 289 ThePointsGuy values and 16 of 1,889 FrequentMiler values become `null`.
  The DoC ones are change-log lines and borrowed terms (a "15 Months" APR read as a $15,000 spend), the ThePointsGuy ones are its ten "rates and fees" lines, and the FrequentMiler ones are values its rows do not write (an issuer inferred for a summary row, "U.S. Bank" where the row says "US Bank").
  Digit-changed quotes are rejected 362 of 362 and 314 of 316 times on two FrequentMiler runs (the two passes match a sibling card's real line), and every accepted quote still passes.
- **Precheck not used:** a `jev-1.13` "does this page hold these fields?" question scored 0.03 on the page with no answers but only 0.29 on a notice that held all five, too weak to skip pages; every model that answered gave the empty page all nulls, at about $0.0013 for the default model.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `V2_FIELDS_MODEL` | `openrouter/google/gemini-2.5-flash-lite` | Model answering the fields |
| `V2_FIELDS_FALLBACK_MODEL` | `openrouter/openai/gpt-6-luna` | Model asked for a piece the fields model could not answer; empty turns it off |
| `V2_RERANK_MODEL` | `cohere/rerank-4-fast` | Passage reranker for long pages with flat schemas |
| `V2_FIELDS_THINKING` | none | Reasoning effort sent with each call (`low`, `medium`, `high`), for reasoning models only |
| `V2_FIELDS_MAX_INPUT_CHARS` | 60000 | Text per model call for schemas without lists; longer pages are reranked |
| `V2_FIELDS_LIST_CHUNK_CHARS` | 20000 | Chunk size for schemas with lists |
| `V2_FIELDS_MAX_CHUNKS` | 60 | Chunks read per page for schemas with lists |
| `V2_FIELDS_CONCURRENCY` | 4 | Model calls at once for one page |
| `V2_FIELDS_MAX_OUTPUT_TOKENS` | 6000 | Answer length per call for schemas without lists |
| `V2_FIELDS_LIST_MAX_OUTPUT_TOKENS` | 16000 | Answer length per call for schemas with lists |

## Cost and observability

- Model spend appears in the response's `cost` (`llm_usd`) and in `gateway_v2_llm_usd_total{purpose}`.
- Every v2 model call is made to the LLM gateway as project `search-gateway:<client id>`, so its per-project usage (`/v1/usage/summary?group_by=project`) shows each app's v2 model spend next to the app's own direct calls.
- A `v2_fields` log record per page answered: source, model, chunks, missing and rejected counts, failed chunks, fields version, error.

## Implementation map

| File | Responsibility |
|---|---|
| `backend/src/gateway/v2/fields.py` | Schema checks, answer schema, structured-data shortcut, chunks and rerank, the model call with retries and repair, verification (`Haystack.locate`), passages (`Haystack.passage`, aligned with the content by `_align`), coercion |
| `backend/src/gateway/v2/extract.py` | `_fields`: per-item answers and their page-cache entry |
| `backend/src/gateway/v2/monitor.py` | Schema fields as the monitored fields; `fields_unavailable`; `fields_version_changed` |
| `backend/src/gateway/v2/llm.py` | `chat_structured` (strict JSON Schema output, lenient parsing) and `rerank` |
| `backend/src/gateway/v2/models.py` | `schema`, `instructions`, `schema_model` on extract and monitor requests |
| `tests/test_v2_fields.py` | Schemas, answer schema, verification (stitched, numbers, list values, whole words), passages, coercion, shortcut, retries, repair, long pages, extract and monitor with caching |
