import asyncio
import json

import pytest

from src.brain.actions import queue
from src.brain.actions.types import Action, ActionType
from src.brain.mcp.caller_context import ToolCaller, caller_scope
from src.brain.mcp.tools.morning_cards import UNLINKED_AREAS, send_morning_cards
from src.db import get_card, update_follow_up, upsert_follow_up

REGISTRY = {
    "alfred": {"chat": "shared", "delivery": {"slack": {"channel_id": "CSHARED"}}},
    "alfred_private": {"chat": "private", "delivery": {"slack": {"channel_id": "DPRIV"}}},
    "family": {"chat": None, "delivery": {"slack": {"channel_id": "CSHARED"}}},
    "humans": {"chat": None, "delivery": {"slack": {"channel_id": "DPRIV"}}},
    "discovery": {"chat": None, "delivery": {"slack": {"channel_id": "DPRIV"}}},
}
CLOSING_RUN = ToolCaller(agent="alfred_private", area="alfred_private")
OVERVIEW = {"line": "Saturday, 17 Oct. 2 things need you.", "detail": {"bullets": ["11:00 Music class"]}}


class FakeNotifier:
    def __init__(self):
        self.posts: list[dict] = []

    async def post_blocks(self, *, channel, text, blocks, thread_ts=None, metadata=None):
        self.posts.append({"channel": channel, "text": text, "blocks": blocks,
                           "thread_ts": thread_ts, "metadata": metadata})
        return f"{len(self.posts)}.0"

    async def post_media(self, media_ids, **kwargs):
        return {}


@pytest.fixture
def slack(isolated_db, monkeypatch):
    monkeypatch.setenv("BRAIN_VERIFY_RUN", "0")
    monkeypatch.setattr("src.orchestrator.registry.AGENT_REGISTRY", REGISTRY)

    async def agenda():
        return ("22:00 Our time",)

    monkeypatch.setattr("src.brain.mcp.tools.morning_cards._today_agenda", agenda)
    notifier = FakeNotifier()
    monkeypatch.setattr("src.brain.mcp._common.notifier", lambda: notifier)
    notifier.reviews = []
    notifier.review_error = None

    async def review(action_id, area, agent):
        notifier.reviews.append((action_id, area))
        return notifier.review_error

    monkeypatch.setattr("src.brain.mcp.tools.actions._ensure_scheduled_review", review)
    return notifier


def send(place, cards, overview=OVERVIEW, caller=CLOSING_RUN):
    with caller_scope(caller):
        return asyncio.run(send_morning_cards({"place": place, "overview": overview, "cards": cards}))


def text(result):
    return result["content"][0]["text"]


_ITEMS = iter(range(1, 10_000))


def card(area="humans", **extra):
    if "follow_up_id" not in extra and area not in UNLINKED_AREAS:
        extra["follow_up_id"] = follow_up("shared" if area == "family" else "private", key=f"card-{next(_ITEMS)}")
    return {"area": area, "emoji": "🎂", "title": "Anjali Rao", "line": "Anjali Rao turns 40 on Wednesday. I have no notes on her yet. Tap Draft wishes and I'll write them.",
            "detail": {"heading": "Anjali · Wed 21 Oct", "bullets": ["Alex · Thu 22"]}, **extra}


def follow_up(place="private", key="k"):
    item = upsert_follow_up(source="slack_private", ref=key, asked_by="owner", place=place,
                            summary="s", dedupe_key=key, first_seen="2026-10-16T05:00:00")
    update_follow_up(item, status="raised")
    return item


def test_each_card_is_a_message_with_its_detail_and_buttons_in_the_thread(slack):
    result = send("private", [card(), card(title="Andrei CV", emoji="📤")])
    assert not result.get("is_error"), text(result)
    posts = slack.posts
    assert len(posts) == 6
    overview, overview_detail, first, first_detail, second, second_detail = posts
    assert overview["thread_ts"] is None and overview_detail["thread_ts"] == "1.0"
    assert first["thread_ts"] is None and first_detail["thread_ts"] == "3.0"
    assert first["blocks"][0]["text"]["text"] == "🎂 *Anjali Rao*\nAnjali Rao turns 40 on Wednesday. I have no notes on her yet. Tap Draft wishes and I'll write them."
    assert [b["type"] for b in first_detail["blocks"]][-1] == "actions"
    assert all(p["channel"] == "DPRIV" for p in posts)
    assert all((p["metadata"] or {}).get("event_type") == "morning_message" for p in posts)
    stored = get_card(int(first_detail["blocks"][-1]["block_id"].removeprefix("card_")))
    assert (stored["summary_ts"], stored["detail_ts"], stored["area"]) == ("3.0", "4.0", "humans")


def test_a_reply_in_a_card_thread_routes_to_its_area(slack, isolated_db):
    send("private", [card()])
    rows = isolated_db.get_db().execute(
        "SELECT area, signal_timestamp FROM notifications ORDER BY rowid").fetchall()
    assert ("humans", 3.0) in [(a, float(t)) for a, t in rows]


def test_a_card_from_the_other_place_sends_nothing(slack):
    result = send("shared", [card(area="humans")])
    assert result["is_error"] and "humans" in text(result)
    assert slack.posts == []


def test_a_private_follow_up_cannot_go_in_the_shared_channel(slack):
    private = follow_up("private")
    result = send("shared", [card(area="family", follow_up_id=private)])
    assert result["is_error"] and private in text(result)
    result = send("shared", [card(area="family", line=f"about {private}")])
    assert result["is_error"]
    assert slack.posts == []


def test_a_card_whose_text_names_a_follow_up_id_is_refused_in_either_place(slack):
    item = follow_up("private")
    named = card(detail={"bullets": [f"Home chart: steps or sleep ({item})"]})
    result = send("private", [named])
    assert result["is_error"] and "follow-up id" in text(result)
    assert slack.posts == []


def test_a_follow_up_card_carries_its_id(slack):
    item = follow_up("private")
    send("private", [card(follow_up_id=item)])
    card_id = int(slack.posts[3]["blocks"][-1]["block_id"].removeprefix("card_"))
    assert get_card(card_id)["follow_up_id"] == item


def propose(action_id, agent, status="pending"):
    queue.insert(Action(id=action_id, type=ActionType.PUSH_NOTIFICATION, payload={"title": "t", "message": action_id},
                        rationale="r", origin_agent=agent, origin_area=agent))
    if status != "pending":
        queue.transition_status(action_id, "pending", status)
    return action_id


@pytest.mark.parametrize("agent, status", [("health", "pending"), ("humans", "rejected")])
def test_an_approval_that_cannot_be_a_button_is_refused_before_anything_is_sent(slack, agent, status):
    """The card's text may say "tap Approve", so the button may not silently go missing."""
    fine, bad = propose("abcdef123456", "humans"), propose("123456abcdef", agent, status)
    result = send("private", [card(approvals=[{"id": fine, "label": "Send"}, {"id": bad, "label": "Other"}])])
    assert result["is_error"] and bad in text(result) and "nothing was sent" in text(result)
    assert fine not in text(result)
    assert slack.posts == []


def test_the_night_runs_proposal_goes_on_the_card_of_its_item(slack):
    from src.db import set_follow_up_work

    item, action = follow_up("private"), propose("abcdef123456", "follow_up")
    set_follow_up_work(item, outcome="prepared", action_ids=[action], night_of="2026-10-16")
    result = send("private", [card(follow_up_id=item, approvals=[{"id": action, "label": "Add"}])])
    assert not result.get("is_error"), text(result)
    assert "Add" in [e["text"]["text"] for e in slack.posts[3]["blocks"][-1]["elements"]]
    assert slack.reviews == [(action, "follow_up")]


def test_a_private_runs_proposal_is_not_approved_from_the_shared_channel(slack):
    from src.db import set_follow_up_work

    item, action = follow_up("shared"), propose("abcdef123456", "follow_up")
    set_follow_up_work(item, outcome="prepared", action_ids=[action], night_of="2026-10-16")
    result = send("shared", [card("family", follow_up_id=item, approvals=[{"id": action, "label": "Add"}])])
    assert result["is_error"] and "private channel" in text(result)
    assert slack.posts == []


@pytest.mark.parametrize("error", [None, "notifier failed"])
def test_a_card_offers_approve_only_once_the_exact_review_was_delivered(slack, error):
    slack.review_error = error
    action = propose("abcdef123456", "humans")
    result = send("private", [card(approvals=[{"id": action, "label": "Send"}])])
    assert slack.reviews == [(action, "humans")]
    assert bool(result.get("is_error")) is (error is not None)
    assert bool(slack.posts) is (error is None)


@pytest.mark.parametrize("failures, retried", [(1, True), (2, False)])
def test_a_failed_thread_reply_does_not_stop_the_cards(slack, monkeypatch, failures, retried):
    post, left = slack.post_blocks, [failures]

    async def flaky(**kwargs):
        if kwargs.get("thread_ts") == "1.0" and left[0]:
            left[0] -= 1
            return None
        return await post(**kwargs)

    monkeypatch.setattr(slack, "post_blocks", flaky)
    result = send("private", [card()])

    assert not result.get("is_error")
    assert [p["blocks"][0]["text"]["text"].splitlines()[0] for p in slack.posts if not p["thread_ts"]][1] == "🎂 *Anjali Rao*"
    assert len(slack.posts) == (4 if retried else 3)
    assert ("already in the channel" in text(result)) is not retried


def test_only_the_closing_run_posts_cards(slack):
    chat = ToolCaller(agent="alfred_private", area="alfred_private", is_reply=True)
    assert send("private", [card()], caller=chat)["is_error"]
    assert slack.posts == []


def test_a_verification_run_writes_the_cards_to_a_file(slack, monkeypatch, tmp_path):
    monkeypatch.setenv("BRAIN_VERIFY_RUN", "1")
    monkeypatch.setattr("src.orchestrator.config.MEMORY_DB_PATH", str(tmp_path / "memory.db"))
    result = send("private", [card()])
    assert slack.posts == [] and "nothing was sent" in text(result)
    written = (tmp_path / "morning-private.md").read_text()
    assert "🎂 *Anjali Rao*\nAnjali Rao turns 40 on Wednesday. I have no notes on her yet. Tap Draft wishes and I'll write them." in written and "Alex" in written


def test_a_bad_card_sends_nothing_and_names_the_field(slack):
    result = send("private", [card(title="")])
    assert result["is_error"] and "title" in text(result)
    assert slack.posts == []



def handled(caller=CLOSING_RUN):
    from src.brain.mcp.tools.morning_cards import handled_cards

    with caller_scope(caller):
        return asyncio.run(handled_cards({}))


def _card_rows():
    from src.db import get_db

    return get_db().execute("SELECT id FROM morning_cards ORDER BY id").fetchall()


def _press(card_id, status, created=None):
    from src.db import get_db, set_card_status

    set_card_status(card_id, status)
    if created:
        get_db().execute("UPDATE morning_cards SET created=? WHERE id=?", (created, card_id))
        get_db().commit()


def test_handled_cards_lists_done_and_dropped_but_not_open_or_the_overview(slack):
    cv_line = "The CV for Andrei is not confirmed as sent. He asked for it on Tuesday. Check sent mail today."
    mail_line = "A job alert from a recruiter is in the inbox and is not in your pipeline. It adds nothing today. Archive it?"
    send("private", [card(title="Andrei CV", line=cv_line),
                     card(title="Weigh-in"),
                     card(title="Mail", line=mail_line)])
    overview, cv, weigh, mail = (row[0] for row in _card_rows())
    _press(cv, "done")
    _press(mail, "dropped")
    _press(overview, "done")

    listing = text(handled())

    assert f"Done | Andrei CV: {cv_line}" in listing
    assert f"Dropped | Mail: {mail_line}" in listing
    assert "Weigh-in" not in listing and "Saturday" not in listing


def test_tomorrow_holds_a_card_back_only_on_the_day_it_was_pressed(slack):
    send("private", [card(title="Today's put-off"), card(title="Yesterday's put-off")])
    _, today, yesterday = (row[0] for row in _card_rows())
    _press(today, "later")
    _press(yesterday, "later", created="2000-01-01T00:00:00")

    listing = text(handled())

    assert "Tomorrow | Today's put-off" in listing
    assert "Yesterday's put-off" not in listing


def test_handled_cards_forgets_answers_older_than_two_weeks(slack):
    send("private", [card(title="Old news")])
    _, old = (row[0] for row in _card_rows())
    _press(old, "done", created="2000-01-01T00:00:00")

    assert text(handled()) == "No cards were marked Done, Tomorrow or Drop."


def test_only_the_closing_run_reads_handled_cards(slack):
    chat = ToolCaller(agent="alfred_private", area="alfred_private", is_reply=True)
    area_run = ToolCaller(agent="family", area="family")
    assert handled(chat)["is_error"] and handled(area_run)["is_error"]


def test_a_card_about_something_open_needs_a_to_do_item(slack):
    result = send("private", [card(follow_up_id=None)])
    assert result["is_error"] and "follow_ups_open" in text(result)
    assert slack.posts == []


def test_news_and_the_notes_card_go_without_an_item(slack):
    news = card(area="discovery", emoji="🗞️", title="Worth knowing")
    notes = card(area="alfred_private", emoji="📝", title="Notes I changed")
    result = send("private", [news, notes], )
    assert not result.get("is_error"), text(result)


def test_the_private_overview_starts_with_the_agenda_the_code_built(slack):
    send("private", [card()])
    overview_detail = slack.posts[1]
    text = json.dumps(overview_detail["blocks"], ensure_ascii=False)
    assert text.index("22:00 Our time") < text.index("11:00 Music class")


def test_the_shared_overview_gets_no_code_built_agenda(slack):
    send("shared", [card(area="family")])
    assert "22:00 Our time" not in json.dumps(slack.posts[1]["blocks"], ensure_ascii=False)


def test_the_agenda_lists_all_day_first_then_by_time_and_says_when_a_source_fails(monkeypatch):
    from src.brain.mcp.tools import icloud_read, morning_cards

    monkeypatch.setattr(icloud_read, "today_events", lambda day: [("22:00", "Our time"), ("all day", "Holiday")])
    monkeypatch.setattr(icloud_read, "reminders_due_on", lambda day: [("10:00", "Re-render the CV")])
    assert asyncio.run(morning_cards._today_agenda()) == (
        "all day Holiday", "10:00 Reminder: Re-render the CV", "22:00 Our time",
    )

    def broken(day):
        raise OSError("no network")

    monkeypatch.setattr(icloud_read, "today_events", broken)
    assert "Calendar could not be read" in asyncio.run(morning_cards._today_agenda())


def test_an_all_day_event_is_listed_as_all_day_and_first(monkeypatch):
    from datetime import date
    from types import SimpleNamespace

    import icalendar

    from src.brain.mcp.tools import icloud_read

    def event(start: str):
        return SimpleNamespace(icalendar_instance=icalendar.Calendar.from_ical(
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:1\r\n"
            f"SUMMARY:{'Holiday' if 'DATE' in start else 'Early'}\r\n{start}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ))

    found = [event("DTSTART:20261017T063000"), event("DTSTART;VALUE=DATE:20261017"),
             event("DTSTART;VALUE=DATE:20261018")]
    calendar = SimpleNamespace(search=lambda **_: found)
    principal = SimpleNamespace(calendars=lambda: [calendar])
    monkeypatch.setattr(icloud_read, "caldav_client", lambda: SimpleNamespace(principal=lambda: principal))

    assert icloud_read.today_events(date(2026, 10, 17)) == [("all day", "Holiday"), ("06:30", "Early")]
