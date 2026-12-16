"""Article mode keeps the story's own text: the paragraphs main-content extraction drops are recovered from the
article's container, markup after an early "</body>" is read as body, a story only in the schema.org data is taken
from there, and a provider's whole-page Markdown copy gives its article, not the page's other stories
(a replay of stored articles, 2026-10-30)."""
import json

from gateway.v2 import content as c
from v2_support import CHALLENGE, FakeKeenable, _extract, env  # noqa: F401


def para(topic, n=1):
    return (f"The district board voted on {topic} at its meeting, and paragraph {n} of the story explains the plan "
            f"in full detail for readers.")


LEAD, P1, LINKED, P2, P3, TAIL = (para("the lead"), para("the first", 1), para("the linked", 2), para("the second", 3),
                                  para("the third", 4), para("the closing", 5))
BIO = "Jane Doe is a staff reporter covering schools and education policy in the county for the newspaper since 2019."
TEASER = "Summary of another story about a different district that also discussed its own budget and buses this week."


def test_dropped_paragraphs_in_the_article_container_are_recovered_in_page_order():
    # A lead beside the body field (EdTech), a paragraph that is a link (BLOX), a closing paragraph in a figure
    # (Illinois Policy); an author note and the teasers below the story stay out.
    html = (f"<html><body><nav><a href='/'>Home</a></nav><article><div class='intro'><p>{LEAD}</p></div>"
            f"<div class='field-body'><div><p>{P1}</p><p><a href='/x'>{LINKED}</a></p><p>{P2}</p><p>{P3}</p></div>"
            f"<figure class='dw-wrap'><p>{TAIL}</p></figure></div><div class='author-bio'><p>{BIO}</p></div></article>"
            f"<div class='related'><h3><a href='/y'>Another district approves its own budget plan</a></h3>"
            f"<p>{TEASER}</p></div></body></html>")
    article = "\n".join([P1, P2, P3])        # what main-content extraction kept
    added = c.complete_article(html, article)
    assert [t for _, t in added] == [LEAD, LINKED, TAIL]
    assert c.insert_paragraphs(article, added, "\n").split("\n") == [LEAD, P1, LINKED, P2, P3, TAIL]


def test_loose_text_in_a_div_is_read_as_paragraphs_and_a_teaser_headline_ends_the_article():
    # DotMed keeps its story as text and <b> runs in one div; a headline link after it starts the next story.
    html = (f"<html><body><div id='storyWrapper'><b>{LEAD}</b><br><br>{P1}<br><br>{P2}<br><br>{P3}<br><br>{TAIL}"
            f"<h4><a href='/z'>Another story headline about bus routes</a></h4>{TEASER}</div></body></html>")
    added = c.complete_article(html, "\n".join([P2, P3]))
    assert [t for _, t in added] == [LEAD, P1, TAIL]


def test_prose_between_kept_paragraphs_is_taken_without_a_container():
    # Kept paragraphs spread over the whole page give no container: only what lies between them is the article's.
    html = (f"<html><body><p>{P1}</p><p>{P2}</p><p>{P3}</p><div><p>{TEASER}</p></div></body></html>")
    added = c.complete_article(html, "\n".join([P1, P3]))
    assert [t for _, t in added] == [P2]


def test_markup_after_an_early_body_close_is_body():
    # Rocky Mountain Voice's theme closes the document after its menu and prints the story after it.
    story = "".join(f"<p>{para('the closure', i)}</p>" for i in range(1, 8))
    html = ("<html><head><title>Closure</title></head><body><nav><a href='/'>Home</a> <a href='/news'>News</a></nav>"
            "</body></html>\n<div class='single-wrapper'><h1>School closure</h1><div class='single-body'>" + story +
            "</div></div>")
    assert c.body_closed_early(html) != html
    a = c.analyze_html(html, "https://news.example.com/closure")
    assert "paragraph 7 of the story" in a.article_text and a.article_words > 100
    assert c.body_closed_early("<html><body><p>x</p></body></html>\n<!-- end -->") == \
        "<html><body><p>x</p></body></html>\n<!-- end -->"


def test_a_story_only_in_the_schema_org_data_is_the_article():
    # Tampa Bay's article page held its comment policy and e-Newspaper promotion; the story was in articleBody.
    body = "\n".join(para("door locks", i) for i in range(1, 8))
    ld = {"@context": "http://schema.org", "@type": "NewsArticle", "headline": "Door locks", "articleBody": body}
    html = (f"<html><head><title>Door locks</title><script type='application/ld+json'>{json.dumps(ld)}</script></head>"
            "<body><article><p>Anyone can view a sampling of recent comments, but you must be a subscriber to join "
            "the conversation.</p></article></body></html>")
    a = c.analyze_html(html, "https://news.example.com/locks")
    assert a.article_text.split() == body.split() and "_article_body" not in a.structured
    # A page whose own article is the story keeps it.
    page = html.replace("<article><p>Anyone", "<article>" + "".join(f"<p>{para('locks', i)}</p>" for i in range(9)) +
                        "<p>Anyone")
    short = {**ld, "articleBody": para("door locks")}
    page = page.replace(json.dumps(ld), json.dumps(short))
    assert "paragraph 8 of the story" in c.analyze_html(page, "https://news.example.com/locks").article_text


# Shaped like 28/22 News' video page as Keenable copied it: the story's one paragraph, then the summaries of the
# page's other videos under linked headlines (some cut short with an ellipsis), then the player's tabs.
VIDEO_TITLE = "Geisinger marks milestone with final beam on new tower | 28/22 News"
VIDEO_STORY = ("DANVILLE, MONTOUR COUNTY (WBRE/WYOU) — The final beam of a new 11-story hospital building was placed "
               "Thursday morning at its medical center in Danville, marking a major milestone for Geisinger.")
VIDEO_PAGE = "\n\n".join([
    "[Video 3](https://www.2822news.com/video/geisinger-marks-milestone/12319048/)", "NOW PLAYING", VIDEO_STORY,
    "![Image 1](https://cdn.example.com/1.jpg)",
    "## [North Pocono Trail officially opens in Dunmore |…](https://www.2822news.com/video/north-pocono-trail/1/)",
    "DUNMORE, LACKAWANNA COUNTY (WBRE/WYOU) — Officials have opened the new North Pocono Trail in Dunmore during a "
    "ribbon cutting ceremony on Thursday morning.",
    "![Image 2](https://cdn.example.com/2.jpg)",
    "## [Students step onto construction site | 28/22 News](https://www.2822news.com/video/students/2/)",
    "ELMHURST TOWNSHIP, LACKAWANNA COUNTY (WBRE/WYOU) — Some kids in Lackawanna County are gaining real world "
    "experience on job sites years before they graduate.",
    "*   [Top Video](https://www.2822news.com/video/x#tab-2TopVideo)\n*   [Weather](https://www.2822news.com/video/x#w)\n"
    "*   [Sports](https://www.2822news.com/video/x#s)",
])


def test_a_whole_page_markdown_copy_gives_its_article_not_the_other_stories():
    assert c.markdown_article(VIDEO_PAGE, VIDEO_TITLE) == VIDEO_STORY
    out = c.provider_article(VIDEO_PAGE, VIDEO_TITLE, "2026-10-29", None)
    assert out == f"# {VIDEO_TITLE}\nPublished: 2026-10-29\n\n{VIDEO_STORY}"


def test_a_related_box_inside_the_story_keeps_both_halves_and_drops_the_box():
    # Portage la Prairie's copy put two related-story links between its lead and the rest of the story.
    lead, rest = [para("the lead", i) for i in range(3)], [para("the rest", i) for i in range(3)]
    md = "\n\n".join(["[Skip to content](https://news.example.com/#c)", *lead, "---",
                      "*   [Portage teacher loses licence over secret texts](https://news.example.com/a)\n"
                      "*   [Manitoba schools ban private online messaging](https://news.example.com/b)",
                      "### Division already has a policy", *rest,
                      "*   [Home](https://news.example.com/)\n*   [News](https://news.example.com/news)"])
    out = c.markdown_article(md, "Portage schools reviewing digital safeguards for the board")
    assert out.split("\n\n") == [*lead, "### Division already has a policy", *rest]


def test_the_story_starts_at_its_title_heading():
    # RamaOnHealthcare's copy opens with its search help, longer prose than the story; a byline line stays out, and
    # an excerpt cut short with an ellipsis is still the story's.
    help_text = [f"You may use operator number {i} to combine keywords and narrow the search results you see." for i in range(6)]
    story = [para("the Epic rollout"), "“This past weekend marked the transition for our region,” the CIO told Becker's in an emailed statement…"]
    md = "\n\n".join(["About Rama SmartSearch", *help_text, "## UPMC moves 15 hospitals onto Epic",
                      "Becker's Healthcare October 6, 2026 Naomi Diaz", *story, "## Today's Sponsor"])
    assert c.markdown_article(md, "UPMC moves 15 hospitals onto Epic").split("\n\n") == story


def test_the_next_story_of_an_infinite_scroll_copy_ends_the_article():
    # Gulf Business' copy held five articles one after another; each next one opens with its headline and lead image.
    # The story's own short subheadings, and a paragraph set as a heading over a photo, do not end it.
    title = "Heroic flydubai pilot speaks to Modi from UAE hospital bed"
    first = [para("the pilot", i) for i in range(3)]
    bio = "## Powell touts 26 years of experience in education, including teaching in alternative and high achievement schools."
    md = "\n\n".join([f"### {title}", "![](https://cdn.example.com/a.jpg)", first[0], "### UAE investigation continues",
                      "![](https://cdn.example.com/b.jpg)", first[1], bio, "![](https://cdn.example.com/c.jpg)", first[2],
                      "### Dubai schools can change start times – here's what KHDA says",
                      "![](https://cdn.example.com/d.jpg)", *[para("start times", i) for i in range(4)]])
    out = c.markdown_article(md, title).split("\n\n")
    assert out == [first[0], "### UAE investigation continues", first[1], bio, first[2]]


def test_a_copy_with_no_article_about_its_title_has_none():
    # WVUA 23's video page: the only prose is a privacy notice.
    md = "\n\n".join(["[Sign Up](https://tv.example.com/signup)", "Your browser is out of date and potentially "
                      "vulnerable to security risks, so we recommend switching to one of the following browsers.",
                      "We won't sell your personal information to inform the ads you see on this website today."])
    assert c.markdown_article(md, "Tuscaloosa VA Medical Center receives funding for improvements") is None


def test_article_mode_reads_the_article_from_a_keenable_copy(env):
    url = "https://www.2822news.com/video/geisinger-marks-milestone/12319048"
    env["fetcher"].pages[url] = (403, CHALLENGE)
    env["fakes"]["keenable"] = FakeKeenable(fetch_content=VIDEO_PAGE, title=VIDEO_TITLE)
    item = _extract(env, [url], mode="article", paid_fallback=False)["items"][0]
    assert item["status"] == "ok" and item["tier"] == "keenable_index" and item["content_mode"] == "article"
    assert item["content"] == f"# {VIDEO_TITLE}\n\n{VIDEO_STORY}" and "warnings" not in item
    assert item["quality"]["full_words"] > item["quality"]["article_words"] and item["quality"]["kept_ratio"] < 0.6
    # Full mode, and a copy with no article, stay as Keenable wrote them, and say so.
    full = _extract(env, [url], mode="full", paid_fallback=False)["items"][0]
    assert full["content_mode"] == "provider" and "North Pocono Trail" in full["content"]
    assert full["warnings"] == ["mode_not_applicable_to_provider_markdown"]
    env["fakes"]["keenable"].fetch_content = "\n\n".join(
        f"We won't sell your personal information to inform the ads you see, choice number {i} of this notice."
        for i in range(8))
    none = _extract(env, [url], mode="article", paid_fallback=False)["items"][0]
    assert none["content_mode"] == "provider" and none["warnings"] == ["mode_not_applicable_to_provider_markdown"]
