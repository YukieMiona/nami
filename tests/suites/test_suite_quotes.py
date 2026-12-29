#!/usr/bin/env python3
"""Unified domain test suite: Quote Matching, Anchors, and Reply Disentanglement.

Consolidates legacy test suites:
- Conversational turn anchor alignment.
- Line tagging and segment boundary parsing.
- Multi-segment anchor mapping.
- Explicit quote ID parsing.
- Full spectrum reply origin extraction.
- Self-reply prevention guard.
- Deep nested quote and blockquote handling.
- Interjection anchor locking.
- Historical message backfill and quote recovery.

Follows talk-normal plain technical standards.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from types import SimpleNamespace

if hasattr(sys.stdout, "reconfigure"):
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)

import _botroot

ROOT = str(_botroot.code_root())
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.db import Store
from app.handlers.compose import resolve_segment_anchors
from app.reply_parse import parse_reply_bubbles
from app.quotes import Quote, clip, fold_long_code_blocks, render_flag

PASS = 0
FAIL = 0


_CHECK_RAISE_ON_FAIL = True
try:
    from ._fixtures import check
except (ImportError, ValueError):
    from tests.suites._fixtures import check


def test_s1_segment_quote_ids_parsing() -> None:
    print("--- Section 1: Explicit segment quote IDs parsing ---")
    text = "[[回复:9001]] 第一段\n[[回复:9002]] 第二段"
    ids = [b.quote_id for b in parse_reply_bubbles(text)[0]]
    check("s1_quote_ids_extracted", ids == [9001, 9002], ids)

    empty_ids = [b.quote_id for b in parse_reply_bubbles("普通文本没有任何指令")[0]]
    check("s1_empty_on_no_directive", empty_ids == [0], empty_ids)


def test_s2_code_block_folding_and_clip() -> None:
    print("--- Section 2: Code block folding and clip ---")
    lines = ["x = " + str(i) for i in range(100)]
    long_code = "```python\n" + "\n".join(lines) + "\n```"
    folded = fold_long_code_blocks(long_code, max_chars=120)
    check("s2_code_block_folded", len(folded) < len(long_code) and ("..." in folded or "代码" in folded), folded)

    clipped = clip("A" * 200, limit=50)
    check("s2_clipped_length", len(clipped) <= 53)

    q = Quote(author="Alice", text="原话", is_bot=False)
    flag = render_flag(q)
    check("s2_render_flag_valid", "Alice" in flag)

    # Section 2.1: Inter-segment interruption detection
    from app.db import Store
    from app.handlers.stream import was_interrupted_by_human
    inter_store = Store(":memory:")
    try:
        inter_store.messages._add(-1001, 1001, "Bot", "Bot Segment 1", kind="bot", message_id=1001)
        check("s2_not_interrupted_initially", was_interrupted_by_human(inter_store, -1001, 1001, 1001) is False)

        inter_store.messages._add(-1001, 1002, "Human", "Human Interruption", kind="chat", message_id=1002)
        check("s2_interrupted_by_human_detected", was_interrupted_by_human(inter_store, -1001, 1001, 1001) is True)
    finally:
        inter_store.close()


def test_s5_old_message_is_never_a_segment_target() -> None:
    import time
    from types import SimpleNamespace

    from datetime import datetime, timezone

    from app.handlers.batching import _own_photos_just_before

    print("--- Section 5: an old message is not a reply target; a photo before a question is seen ---")
    store = Store(":memory:")
    try:
        store.messages._add(-77, 1001, "A", "很长的一段哲学感言", kind="chat", message_id=7001)
        store.messages._add(-77, 1001, "A", "https://example.com/x", kind="chat", message_id=7002)
        store._conn.execute("UPDATE messages SET ts = ? WHERE message_id = 7001", (int(time.time()) - 14615,))
        anchors = resolve_segment_anchors(
            chat_id=-77, store=store, segments=["一句", "两句"], default_anchor=0, explicit_ids=[0, 7001]
        )
        check("s5_four_hour_old_target_is_dropped", 7001 not in anchors, repr(anchors))
        fresh = resolve_segment_anchors(
            chat_id=-77, store=store, segments=["一句"], default_anchor=0, explicit_ids=[7002]
        )
        check("s5_recent_target_is_kept", fresh == [7002], repr(fresh))
    finally:
        store.close()

    unprompted = resolve_segment_anchors(
        chat_id=-78, store=_ten_minutes_old_store(), segments=["一句"], default_anchor=0, explicit_ids=[8001], max_age=180
    )
    check("s5_unprompted_ten_minute_target_is_dropped", 8001 not in unprompted, repr(unprompted))

    now = time.time()

    def msg(mid, uid, at=now, anonymous=False):
        return SimpleNamespace(
            message_id=mid,
            from_user=SimpleNamespace(id=uid),
            sender_chat=SimpleNamespace(id=1) if anonymous else None,
            date=datetime.fromtimestamp(at, timezone.utc),
        )

    mine, theirs = (msg(10, 5), "photo", now - 4), (msg(11, 6), "photo", now - 2)
    picked = _own_photos_just_before([mine, theirs], msg(12, 5))
    check("s5_only_the_askers_photo", picked == [mine], repr(picked))
    check("s5_other_member_photo_does_not", _own_photos_just_before([theirs], msg(12, 5)) == [])
    check("s5_old_photo_does_not", _own_photos_just_before([(msg(10, 5), "photo", now - 500)], msg(12, 5)) == [])
    late_build = _own_photos_just_before([(msg(10, 5), "photo", now - 200)], msg(12, 5, at=now - 196))
    check("s5_time_counts_from_the_question", late_build != [], repr(late_build))
    check("s5_anonymous_admin_does_not", _own_photos_just_before([mine], msg(12, 5, anonymous=True)) == [])
    batch = [SimpleNamespace(message=mine[0], media_kind="photo")]
    check("s5_photo_in_the_batch_is_not_repeated", _own_photos_just_before([mine], msg(12, 5), batch) == [])


def _ten_minutes_old_store():
    import time

    store = Store(":memory:")
    store.messages._add(-78, 1001, "A", "十分钟前的话", kind="chat", message_id=8001)
    store.messages._add(-78, 1001, "A", "刚说的话", kind="chat", message_id=8002)
    store._conn.execute("UPDATE messages SET ts = ? WHERE message_id = 8001", (int(time.time()) - 600,))
    return store


def test_s3_self_reply_prevention() -> None:
    print("--- Section 3: Self-reply prevention guard ---")
    store = Store(":memory:")
    try:
        # Pre-seed bot's own message and human message in store
        # Bot's own message (user_id=9999) must be excluded from candidate anchors
        store.messages._add(12345, 9999, "小鲸", "机器人自己的发言", kind="bot", message_id=8888)
        store.messages._add(12345, 1001, "Alice", "人类群友的提问", kind="chat", message_id=8889)

        anchors = resolve_segment_anchors(
            chat_id=12345,
            store=store,
            segments=["回答第一句", "回答第二句"],
            default_anchor=8889,
            bot_id=9999,
        )
        check("s3_anchors_returned_as_list", isinstance(anchors, list) and len(anchors) == 2)
        check("s3_default_anchor_assigned", anchors[0] == 8889 and anchors[1] == 0)
        check("s3_bot_message_excluded_from_anchors", 8888 not in anchors)

        # Streamer finish, self-reply guard, and message persistence
        from app.handlers.stream import Streamer

        class FakeStreamMsg:
            def __init__(self, chat_id: int, mid: int):
                self.chat = SimpleNamespace(id=chat_id)
                self.message_id = mid

        class FakeStreamBot:
            def __init__(self):
                self.id = 9990001001
                self.edits: list[dict] = []
            async def send_message(self, chat_id: int, text: str, **kwargs):
                return SimpleNamespace(message_id=7001)
            async def edit_message_text(self, text: str, chat_id: int, message_id: int, **kwargs):
                self.edits.append({"text": text, "chat_id": chat_id, "message_id": message_id})
                return SimpleNamespace(message_id=message_id)

        stream_bot = FakeStreamBot()
        stream_msg = FakeStreamMsg(chat_id=12345, mid=100)
        streamer = Streamer(stream_bot, stream_msg, store=store, bot_name="小鲸", anchor=100)
        streamer.message_id = 7001

        finished = asyncio.run(streamer.finish("流式首段最终文本"))
        check("s3_streamer_finish_succeeded", finished is True)
        recent_mems = store.messages.recent(12345, limit=5)
        check("s3_streamer_persisted_to_store", any("流式首段最终文本" in m["text"] for m in recent_mems))

        # With the limit of the gate, bubbles to two targets do not merge; the limit goes
        # up to the number of targets (`most` or less). With `most` of 1, they merge, and bubble 1 keeps its target.
        from app.reply_parse import fit_bubbles
        two = fit_bubbles(["回答甲", "回答乙"], [101, 102], 1, most=3, first_target=101)
        check("s3_fit_keeps_two_targets_apart",
              (two.texts, two.quote_ids, two.limit, two.merged, two.left_out) == (["回答甲", "回答乙"], [101, 102], 2, 0, 0),
              str(two))
        one = fit_bubbles(["回答甲", "回答乙"], [101, 102], 1, most=1, first_target=101)
        check("s3_fit_most_1_merges", (one.texts, one.quote_ids, one.merged) == (["回答甲，回答乙"], [101], 1), str(one))

        # A single target with a limit of 1: the second bubble is merged, not cut.
        same = fit_bubbles(["回答第一句", "回答第二句"], [101, 0], 1, most=3, first_target=101)
        check("s3_fit_keeps_the_excess_text",
              (same.texts, same.quote_ids, same.merged, same.left_out) == (["回答第一句，回答第二句"], [101], 1, 0), str(same))

        # A merge does not give bubble 1 a target that it did not have.
        moved = fit_bubbles(["嗯", "十点关门"], [0, 722], 1, first_target=0)
        check("s3_fit_bubble_1_keeps_no_target", (moved.texts, moved.quote_ids) == (["嗯，十点关门"], [0]), str(moved))
    finally:
        store.close()

    # A sent bubble whose own message ID is its quote target is stored without the quote.
    import dataclasses

    from app.config import Settings
    from app.handlers.stream import send_segments

    class SameIdBot:
        id = 9999

        async def send_message(self, chat_id: int, text: str, **kwargs):
            return SimpleNamespace(message_id=7101)

        async def send_chat_action(self, *args, **kwargs):
            return True

    settings = dataclasses.replace(Settings.load(), segment_delay_min=0.0, segment_delay_max=0.0, sticker_enabled=False)
    for anchor, want in ((7101, 0), (7100, 7100)):
        store = Store(":memory:")
        try:
            store.messages._add(-100346, 1001, "Alice", "人类群友的提问", kind="chat", message_id=7100)
            message = SimpleNamespace(chat=SimpleNamespace(id=-100346, type="supergroup"), message_id=7100,
                                      from_user=SimpleNamespace(id=1001), message_thread_id=None)
            sent = asyncio.run(send_segments(
                SameIdBot(), message, settings=settings, store=store, llm=None, bot_name="小鲸",
                segments=["回答"], emotion="", anchor=anchor,
            ))
            row = next((r for r in store.messages.recent(-100346, 10) if r["user_id"] == 9999), {})
            check(f"s3_stored_quote_target_{anchor}", sent is True and row.get("reply_to_id") == want, row)
        finally:
            store.close()



def test_stream_keeps_the_first_spaced_bubble() -> None:
    from app.handlers.stream import Streamer
    from app.reply_parse import parse_reply, stream_text
    from tests.doubles import replykit as kit

    for n in (49, 50, 51, 100, 101, 150):
        for mark in ("", "，"):
            line = "中a" * 40 + mark + "海b" * (n - 40)
            with contextlib.closing(Store(":memory:")) as store:
                bot = kit.FakeBot()
                msg = kit.fake_message("hello", kit.chat(1000 + 2 * n + int(bool(mark))))
                stream = Streamer(bot, msg, store=store, bot_name="Nami", anchor=msg.message_id)
                asyncio.run(stream.on_text(stream_text(line + "|||")))
                first = parse_reply(line, sticker_enabled=False)[0][0]
                sent = [item.text for item in bot.sends]
                check(f"stream_spaced_{n}_{bool(mark)}", sent == [first] and len(first.replace(" ", "")) <= 201, sent)


def test_s3_streamer_preflight_calibration_with_recent_messages() -> None:
    print("--- Section 3b: Streamer preflight anchor calibration with recent messages ---")
    import asyncio
    import time

    from app.handlers.stream import Streamer

    class DummyChat:
        id = -1001

    class DummyMessage:
        message_id = 9999
        chat = DummyChat()
        reply_to_message = None

    class DummySent:
        message_id = 12345

    class DummyBot:
        id = 999
        async def send_message(self, *args, **kwargs):
            return DummySent()

    now_ts = int(time.time())

    class DummyStore:
        messages = property(lambda self: self)  # this store is its own messages group

        def recent(self, chat_id: int, limit: int = 12):
            return [
                {"id": 8881, "message_id": 1001, "text": "今天天气真好，出去散步", "ts": now_ts},
                {"id": 8882, "message_id": 1002, "text": "显卡价格暴跌了吗？想买4090", "ts": now_ts},
                # A newer line from another member: 1002 is not the newest, so it is quoted.
                {"id": 8883, "message_id": 1003, "text": "哈哈", "ts": now_ts},
            ]

        def anchor_labels(self, chat_id: int, mid: int):
            if mid == 1002:
                return "user", "显卡价格暴跌了吗？想买4090"
            return "user", "今天天气真好，出去散步"

    streamer = Streamer(
        bot=DummyBot(),
        message=DummyMessage(),
        store=DummyStore(),
        bot_name="小鲸",
        anchor=1001,
    )
    long_text = "4090显卡现在价格确实降了不少呢，如果你想买的话现在可以多关注一下各大电商平台的官方旗舰店或者百亿补贴活动，应该能蹲到不错的优惠。"
    # The streamer gets the first bubble as the reply sends it (`stream_text`), so the calibration reads that text.
    asyncio.run(streamer.on_text(long_text))
    check("s3_streamer_calibrated_anchor", streamer._anchor == 1002, f"anchor={streamer._anchor}")
    check("s3_streamer_calibrated_quote", "4090" in (streamer._quote or ""), f"quote={streamer._quote}")


def test_s4_a_price_or_a_day_in_brackets() -> None:
    """A price, a date or a time that she puts in brackets after a word goes out. A gesture, a note of the prompt and a plan
    of the model do not, also with a number or a day in them."""
    print("--- Section 4: a price or a day in brackets ---")
    from app.reply_parse import parse_reply, stream_text

    for raw in (
        "三个人一共 120(每人 40)", "三个人一共 120 (每人 40)", "票价（1,200 元）好贵", "打折了（折后 59 块）", "Tickets are cheap ($12.50 each)", "It is far (40 dollars per person)", "映画（1,800 円）行こ",
        "明天(周六)去不去", "生日（3 月 5 日 周四）记得", "Dinner on the 24th (Thursday)", "See you soon (Jan 5th)", "12 月 27 日(土)に行く", "今度の土曜（日曜日）に行く",
        "晚上见（大概 20:30 左右）", "明天（晚上 8 点）开黑", "开会（21:30-22:00）去了", "下次（下周三 19:30）见", "Call me later (after 6 pm)", "今度の土曜（たぶん 3 時くらい）に行く",
        "太贵了（笑）(每人 40)", "（笑）一共 120（每人 40）", "一共 120(每人 40)吧（笑）", "[图书推荐]这本(40 元)好看", "选 a) 就周六来(周六)吧",
    ):
        changes: list[str] = []
        got = parse_reply(f"嗯嗯|||{raw}", changes=changes)[0]
        check(f"s4_a_detail_stays_{raw}", got == ["嗯嗯", raw] and changes == [], (got, changes), raise_on_fail=False)
        shown = stream_text(raw + "|||")
        check(f"s4_a_detail_shows_in_the_stream_{raw}", shown == raw, shown, raise_on_fail=False)
    for note in (
        "(盯着你看了3秒)", "(歪头想了 3 秒钟)", "（这张图里一共有 3 只猫猫）", "（他今天已经问了 3 次了）", "（对方刚刚发了 2 条消息）", "（先安慰一下，再分 3 步岔开）", "（分 3 步糊弄过去：先笑）", "（对方已经等了 3 天）", "（用户第 3 遍问）",
        "（群友点了 3）", "(from the group 3)", "(the user sent 3 photos)", "(reply in 2 short lines)", "(I waited 3 hours)", "（ユーザーは 3 回も聞いた）", "(大概就这样糊弄过去)", "（现在已经是周六的凌晨了所以要用困倦的语气来说这句话才行）",
        "（周六再说吧）", "（周六要哄她）", "（现在 21:30）", "(it is 6 pm so she is tired)", "（第 3 点）", "（3 次）", "(3)", "（12345）",
        "（她说（周六）再糊弄一下）", "（想起（每人 40）这件事就算了）", "（先" + "装" * 34 + "作忘了他说过的周六(周六)这件事吧）",
        "（先装忙，周末(周六)再说", "【其实他说的周六(周六)", "（打算装忘到周六(周六)",
        "(maybe 2)", "(market 2)", "(separate 2)", "(decline 1)", "（一共 3）", "（每个 2）", "(总共 12)",
    ):
        changes = []
        got = parse_reply(f"嗯嗯|||好呀{note}", changes=changes)[0]
        check(f"s4_a_note_goes_{note}", got == ["嗯嗯", "好呀"] and changes[-1:] in (["bracket"], ["dangling_bracket"]), (got, changes), raise_on_fail=False)
    for alone in ("(每人 40)", "（现在已经是周六凌晨 3 点）", "（笑）（每人 40）"):
        got = parse_reply(f"嗯嗯|||{alone}")[0]
        check(f"s4_a_bubble_of_only_brackets_goes_{alone}", got == ["嗯嗯"], got, raise_on_fail=False)
    for pair in (["明天见（下周三 19:30）", "下周三 19:30 见"], ["周六(12:30)", "周六(18:00)"]):
        got = parse_reply("|||".join(pair))[0]
        check(f"s4_the_next_bubble_goes_out_too_{pair[1]}", got == pair, got, raise_on_fail=False)
    # Each word of the forms, one at a time.
    money = "元 块 块钱 塊 塊錢 刀 円 日元 日圓 美元 欧元 歐元 港币 港幣 USD EUR JPY CNY RMB dollar dollars euro euros yen"
    details = [
        *(f"40 {unit}" for unit in money.split()), *(f"{sign}40" for sign in "¥￥$€£"), "3 万日元", "3 千元", "12.50 euros each", "40 each", "$40 per person",
        *(f"{lead} 40" for lead in "每人 人均 一人 1 人 一个人 一個人 折后 折後 税込".replace("1 人", "1人").split()), *(f"{lead} 40 元" for lead in "每个 每個 一共 总共 總共 原价 原價 现价 現價".split()),
        *(f"{lead}{day}" for lead in ("", "这", "這", "下", "上", "本") for day in ("周六", "週六", "星期六", "礼拜六", "禮拜六", "周末")), "土曜", "日曜日", "27 日", "27 号", "27 號", "2027 年 1 月 5 日",
        *(f"{lead}{day}day" for lead in ("", "this ", "next ", "last ") for day in "mon tues wednes thurs fri satur sun".split()),
        *(f"{month} 5" for month in "Jan January Feb February Mar March Apr April May June July Aug August Sept September Oct October Nov November Dec December".split()), "Jan 1st", "Jan 2nd", "Jan 3rd", "Dec. 24th",
        *(f"{lead} 8 点" for lead in "凌晨 早上 上午 中午 下午 傍晚 晚上 今晚 明晚 午前 午後 朝 夜".split()), *(f"{lead} 6 pm" for lead in "at after before around by about".split()), "8 點半", "3 時半", "6 a.m.", "6:30 pm",
        *(f"8 点{end}" for end in "前 后 後 左右 开始 開始 起 まで から 頃 ごろ くらい ぐらい".split()), *(f"{lead} 8 点" for lead in "大概 大约 大約 约 約 たぶん".split()),
        *(f"周六{mark}周日" for mark in (" ", ", ", "，", " ~ ", "～", " - ", "—", "–")), "周六 周日 19:30",
    ]
    lost = [d for d in details if "".join(parse_reply(f"嗯嗯|||票({d})吧")[0][1:]).replace(" ", "") != f"票({d})吧".replace(" ", "")]
    check("s4_each_form_stays", len(details) > 150 and lost == [], lost, raise_on_fail=False)
    got = parse_reply("嗯嗯|||票(周六 周日 19:30 40 元)吧")[0]
    check("s4_four_parts_are_no_detail", got == ["嗯嗯", "票吧"], got, raise_on_fail=False)


def test_s4_media_tags_recognised_in_every_locale() -> None:
    print("--- Section 4: Media tags and reply prefixes across locales ---")
    from app import i18n
    from app.handlers.quoting import is_synthetic_quote_label
    from app.reply_parse import _clean_segment, parse_reply, stream_text

    for loc in ("zh", "en"):
        for key in ("tag_photo", "quote_voice", "quote_sticker", "tag_message"):
            tag = i18n.t(key, locale=loc)
            check(f"s4_{loc}_{key}_is_synthetic", is_synthetic_quote_label(tag), tag)
        check(f"s4_{loc}_voice_dur_is_synthetic", is_synthetic_quote_label(i18n.t("quote_voice_dur", locale=loc, dur=7)))
    check("s4_plain_text_not_synthetic", not is_synthetic_quote_label("[just brackets] hello"))
    check("s4_zh_reply_prefix_stripped", _clean_segment("（回复 老王：你好）好的") == "好的")
    # A short aside stays; a stage direction, a note with a colon or a thinking label does not.
    check("s4_short_aside_kept", _clean_segment("你才是 bot ！（气鼓鼓）") == "你才是 bot ！（气鼓鼓）")
    # A link with an upper-case scheme keeps its text.
    from app.reply_parse import _full_width_asides
    check("s4_upper_case_link_untouched", _full_width_asides("看 HTTPS://a.example/x(笑) 这个(笑)") == "看 HTTPS://a.example/x(笑) 这个（笑）",
          _full_width_asides("看 HTTPS://a.example/x(笑) 这个(笑)"))
    check("s4_empty_aside_kept", _clean_segment("残局可别指望我一穿三（）") == "残局可别指望我一穿三（）")
    check("s4_long_action_stripped", _clean_segment("（她慢慢放下泡面看向窗外）嗯") == "嗯")
    check("s4_colon_note_stripped", _clean_segment("（叹气：别用老式cmd了）好吧") == "好吧")
    check("s4_thinking_label_stripped", _clean_segment("（思考）嗯") == "嗯")
    # 2026-11-06: （笑） and （叹气） stay; (笑) is written as （笑）.
    check("s4_halfwidth_aside_made_fullwidth", _clean_segment("转晕了没(笑)") == "转晕了没（笑）")
    check("s4_halfwidth_quiet_aside", _clean_segment("(小声)其实我也不会") == "（小声）其实我也不会")
    check("s4_aside_after_digits_and_latin", _clean_segment("666(笑)") == "666（笑）" and _clean_segment("修完 bug(笑)") == "修完 bug（笑）")
    check("s4_different_asides_not_duplicate", parse_reply("（气鼓鼓）|||（小声）")[0] == ["（气鼓鼓）", "（小声）"] and len(parse_reply("好(笑)|||好(哭)")[0]) == 2)
    check("s4_next_sentence_aside_not_kept", _clean_segment("好吗？（小声）其实我不会。", max_sentences=1) == "好吗？")
    check("s4_laugh_direction_stripped", _clean_segment("（笑着摇头）好") == "好" and _clean_segment("（叹气摇头）") == "")
    check("s4_url_aside_not_rewritten", "（" not in _clean_segment("看 https://a.com/x(笑) 这个"))
    check("s4_aside_after_url_in_segment", _clean_segment("看 https://a.com，转晕了没(笑)").endswith("转晕了没（笑）"))
    check("s4_adjacent_halfwidth_asides", _clean_segment("好(笑)(笑)") == "好（笑）（笑）")
    check("s4_other_halfwidth_bracket_stripped", _clean_segment("苹果(水果)很好吃") == "苹果很好吃")
    check("s4_halfwidth_tilde_aside", _clean_segment("好(笑～)") == "好（笑～）")
    check("s4_aside_after_capped_sentence", _clean_segment("好吗？(笑)，后面的话", max_sentences=1) == "好吗？（笑）")
    check("s4_aside_after_call_not_rewritten", "（" not in _clean_segment("f()(笑)"))
    check("s4_aside_after_url_and_cjk", _clean_segment("看这个 https://a.com好玩(笑)").endswith("好玩（笑）"))
    check("s4_shared_aside_not_duplicate", parse_reply("嗯(笑)|||对(笑)")[0] == ["嗯（笑）", "对（笑）"], str(parse_reply("嗯(笑)|||对(笑)")[0]))
    check("s4_repeated_aside_bubbles_merged", parse_reply("（气鼓鼓）|||（气鼓鼓）")[0] == ["（气鼓鼓）"])
    # Rows of a table share the bars and often a cell. Each one goes out, except the same row again.
    for name, rows, want in (
        ("one_cell_in_common", ["| 周一 | 跑步 |", "| 周二 | 跑步 |", "| 周三 | 休息 |"], 3),
        ("a_longer_word", ["| 茶 | 3 |", "| 绿茶 | 3 |"], 2),
        ("the_cells_in_another_order", ["| 1 | 2 |", "| 2 | 1 |"], 2),
        ("one_cell_more", ["| 甲 | 乙 |", "| 甲 | 乙 | 丙 |"], 2),
        ("a_line_after_the_row", ["| 晚点再聊 |", "晚点再聊"], 2),
        ("the_same_row_again", ["| 周一 | 跑步 |", "| 周一 | 跑步 |"], 1),
        ("the_same_row_with_other_spaces", ["| 周一 | 跑步 |", "|周一|跑步|"], 1),
    ):
        sent = parse_reply("\n".join(rows), sticker_enabled=False)[0]
        check(f"s4_rows_of_a_table_{name}", sent == rows[:want], sent)
    check("s4_aside_and_plain_bubbles_kept", parse_reply("嗯（气鼓鼓）|||嗯")[0] == ["嗯（气鼓鼓）", "嗯"], str(parse_reply("嗯（气鼓鼓）|||嗯")[0]))
    check("s4_halfwidth_ascii_tilde_aside", _clean_segment("好(笑~)") == "好（笑~）")
    check("s4_sigh_tilde_limit", _clean_segment("（叹气～～～）好") == "好")
    check("s4_sigh_aside_kept", _clean_segment("（叹气）好吧") == "（叹气）好吧")
    check("s4_halfwidth_label_stripped", _clean_segment("(思考)好") == "好")
    check("s4_halfwidth_long_stripped", _clean_segment("好(她慢慢放下泡面)") == "好")
    check("s4_code_cjk_arg_not_rewritten", "（" not in _clean_segment("print(你好)"))
    check("s4_halfwidth_aside_bubble_kept", parse_reply("好|||(笑)")[0] == ["好", "（笑）"], str(parse_reply("好|||(笑)")[0]))
    # A bubble framed by asides is words, not a bracket block.
    framed = [parse_reply("（笑）好（逃）")[0], parse_reply("(笑)好(逃)")[0]]
    check("s4_framed_asides_bubble_kept", framed == [["（笑）好（逃）"], ["（笑）好（逃）"]], str(framed))
    check("s4_framed_asides_stream", stream_text("（笑）好（逃）|||") == "（笑）好（逃）", stream_text("（笑）好（逃）|||"))
    check("s4_two_asides_bubble_kept", parse_reply("好|||(笑)(笑)")[0] == ["好", "（笑）（笑）"], str(parse_reply("好|||(笑)(笑)")[0]))
    ids = [b.quote_id for b in parse_reply_bubbles("嗯[[reply:7]]|||（笑）好（逃）")[0]]
    check("s4_framed_asides_quote_ids_aligned", ids == [7, 0], str(ids))
    # Any bracket that is not an aside keeps the bubble a block.
    check("s4_aside_then_monologue_dropped", parse_reply("好|||（笑）（她的内心独白很长很长）")[0] == ["好"])
    check("s4_asides_around_thinking_dropped", parse_reply("好|||（笑）[思考：分析一下]（逃）")[0] == ["好"])
    check("s4_latin_brackets_still_block", parse_reply("好|||（a）好（b）")[0] == ["好"])
    # Any other bracket in the bubble keeps it a block.
    monologue = "（她看了看群里的消息，觉得这个人说的话很有意思但是又不想回复太多，所以决定只说一个字然后假装很忙地离开去做别的事情了）嗯（笑）"
    leaks = {
        "long": monologue,
        "english": "(The user is asking about my weekend so I should reply casually and briefly without detail) ok (笑)",
        "unclosed": "(内心独白很长很长很长(笑)",
        "latin": "（a）好（笑）",
    }
    shown = {k: (parse_reply("好|||" + v)[0], stream_text(v + "|||")) for k, v in leaks.items()}
    check("s4_framed_leaks_dropped", all(v == (["好"], "") for v in shown.values()), str(shown))
    # Her asides or faces are the frame: a short bracket or a note between them goes, and her words stay.
    for name, raw, want in (
        ("action", "（笑）今天好开心（她低头没说话）明天见（逃）", "（笑）今天好开心明天见（逃）"),
        ("price", "（笑）今天好开心（番茄 3 元）明天见（逃）", "（笑）今天好开心明天见（逃）"),
        ("faces", "(^_^)今天好开心(T_T)", "(^_^)今天好开心(T_T)"),
        ("face_action", "(^_^)今天好开心（她低头没说话）明天见(^_^)", "(^_^)今天好开心明天见(^_^)"),
        ("half", "(笑)早(she rubs her eyes)走啦(逃)", "（笑）早走啦（逃）"),
        ("two", "（笑）早（她揉了揉眼睛）走啦（挥了挥小手）拜拜（逃）", "（笑）早走啦拜拜（逃）"),
        ("note", "（笑）早[思考：分析一下]走啦（逃）", "（笑）早走啦（逃）"),
    ):
        got = parse_reply(raw + "|||好")[0], stream_text(raw + "|||")
        check(f"s4_framed_words_{name}", got == ([want, "好"], want), got, raise_on_fail=False)
    for name, raw in (("unit", "（笑）记得带水（大瓶）（500毫升）"), ("sum", "（笑）(1234+1)（逃）")):
        check(f"s4_framed_kept_{name}", parse_reply(raw)[0] == parse_reply("好|||" + raw)[0][1:] != [], parse_reply(raw)[0], raise_on_fail=False)
    for name, raw in (
        ("long", "（笑）早" + monologue.removesuffix("嗯（笑）") + "走啦（逃）"),
        ("open", "（笑）早（她想了想走啦（逃）"),
        ("no_words", "（笑）（她慢慢地低下了头）（逃）"),
        ("not_hers", "（她慢慢地低下了头）早（她走了出去呀）"),
        ("aside_in_long", "（笑）早（" + "她想先试探对方的态度再决定如何回答".ljust(48, "啊") + "（笑））走啦（逃）"),
        ("split", "（笑）" + "早" * 185 + "（她看了消息。偷偷决定不说实话）走啦（逃）"),
        ("no_face", "（笑）早(Do not say!)走啦（逃）"),
        ("face_only", "（笑）(Do not say!)（逃）"),
        ("plan", "(^_^)Plan: 1. Ask for details. 2. Keep it short.(T_T)"),
    ):
        got = parse_reply("好|||" + raw)[0], stream_text(raw + "|||")
        check(f"s4_framed_block_{name}", got == (["好"], ""), got, raise_on_fail=False)
    check("s4_action_aside_stripped", _clean_segment("（翻了个白眼）好的") == "好的")
    check("s4_laugh_aside_kept", _clean_segment("（笑）行吧") == "（笑）行吧")
    bubbles = parse_reply("你才是 bot ！|||（气鼓鼓）")[0]
    check("s4_aside_bubble_kept", bubbles == ["你才是 bot ！", "（气鼓鼓）"], str(bubbles))
    check("s4_aside_bubble_streams", stream_text("（气鼓鼓）|||") == "（气鼓鼓）", stream_text("（气鼓鼓）|||"))
    check("s4_thinking_bubble_dropped", parse_reply("好的|||（思考：他在逗我）")[0] == ["好的"], str(parse_reply("好的|||（思考：他在逗我）")[0]))
    check("s4_en_reply_prefix_stripped", _clean_segment("(reply to Bob: hi) sure thing") == "sure thing")
    from app.reply_parse import _BARE_REPLY_PREFIX_RE

    check("s4_bare_reply_pattern_needs_a_name", _BARE_REPLY_PREFIX_RE.sub("", "replying: sure") == "replying: sure")
    check("s4_bare_reply_pattern_strips_reply_to", _BARE_REPLY_PREFIX_RE.sub("", "reply to Bob: sure") == "sure")


def test_s6_a_poll_reads_as_one_line() -> None:
    """The question, the numbered options and the flags; the counts only when the poll is closed."""
    print("\n--- Section 6: A poll as one line ---")
    from app import i18n
    from app.quotes import poll_line

    def opt(text, votes=0):
        return SimpleNamespace(text=text, voter_count=votes)

    open_poll = SimpleNamespace(
        question="晚饭吃什么？", options=[opt("火锅", 3), opt("拉面", 1)],
        is_anonymous=True, allows_multiple_answers=False, is_closed=False,
    )
    line = poll_line(open_poll)
    check("s6_poll_has_question", "晚饭吃什么？" in line, line)
    check("s6_poll_has_numbered_options", "1. 火锅" in line and "2. 拉面" in line, line)
    check("s6_poll_has_flags", i18n.t("poll_anonymous") in line and i18n.t("poll_single") in line, line)
    check("s6_open_poll_has_no_counts", i18n.t("poll_option_votes", option="火锅", count=3) not in line, line)
    closed = SimpleNamespace(**{**vars(open_poll), "is_closed": True, "allows_multiple_answers": True})
    shut = poll_line(closed)
    check("s6_closed_poll_has_counts", i18n.t("poll_option_votes", option="火锅", count=3) in shut
          and i18n.t("poll_option_votes", option="拉面", count=1) in shut, shut)
    check("s6_closed_poll_says_closed", i18n.t("poll_closed") in shut and i18n.t("poll_multiple") in shut, shut)

    # Odd fields: None, wrong types, bad counts. Nothing raises, and a bad field adds nothing.
    check("s6_no_poll_is_empty", poll_line(None) == "")
    check("s6_empty_poll_is_empty", poll_line(SimpleNamespace(question=None, options=None)) == "")
    check("s6_question_of_wrong_type_is_empty", poll_line(SimpleNamespace(question=5, options=[])) == "")
    check("s6_options_of_wrong_type_are_left_out",
          poll_line(SimpleNamespace(question="Q?", options=5)).startswith(i18n.t("quote_poll_q", question="Q?")))
    odd = SimpleNamespace(
        question="Q?", options=[opt(None), opt(7), opt("A", True), opt("B", -1), opt("C", "3"), opt("D", 2.0)],
        is_anonymous="yes", allows_multiple_answers=None, is_closed=True,
    )
    odd_line = poll_line(odd)
    check("s6_bad_options_skipped_and_numbered", "1. A" in odd_line and "4. D" in odd_line and "5." not in odd_line,
          odd_line)
    check("s6_bad_counts_not_shown", all(
        i18n.t("poll_option_votes", option=o, count=c) not in odd_line
        for o, c in (("A", True), ("A", 1), ("B", -1), ("C", "3"), ("D", 2.0))
    ), odd_line)
    check("s6_flag_of_wrong_type_not_shown", i18n.t("poll_anonymous") not in odd_line
          and i18n.t("poll_public") not in odd_line, odd_line)
    truthy_closed = SimpleNamespace(**{**vars(open_poll), "is_closed": "no"})
    check("s6_closed_must_be_true", i18n.t("poll_closed") not in poll_line(truthy_closed), poll_line(truthy_closed))
    many = SimpleNamespace(question="Q?", options=[opt(f"o{i}") for i in range(20)])
    check("s6_at_most_12_options", "12. o11" in poll_line(many) and "13." not in poll_line(many), poll_line(many))



def test_s7_quote_marks_at_the_edge_of_a_bubble() -> None:
    """A title or a quoted word at the start or the end of a bubble keeps both of its marks; only a mark
    with no partner, or plain quotes around the whole bubble, go (2026-12-04: "《雨に揺れる》？…" went
    out as "雨に揺れる》？…", and "…标着「已下架」" as "…标着「已下架")."""
    print("\n--- Section 7: quote marks at the edge of a bubble ---")
    cases = {
        "《雨に揺れる》？光看歌名就想去海边了|||是谁唱的呀": ["《雨に揺れる》？光看歌名就想去海边了", "是谁唱的呀"],
        "结果整页都标着「已下架」|||连一张封面也没有留下": ["结果整页都标着「已下架」", "连一张封面也没有留下"],
        "「已下架」挺扫兴": ["「已下架」挺扫兴"],
        "《三体》": ["《三体》"],
        "“他说「行」”": ["他说「行」"],
        "“好的”|||“嗯”": ["好的", "嗯"],
        '"ok"': ["ok"],
        "好吧”": ["好吧"],
        "-_-": ["-_-"],
        "'I'm here'": ["I'm here"],
        "‘I’m here’": ["I’m here"],
        "don't'": ["don't"],
        "「回复 小明：好的」": ["好的"],
    }
    for raw, want in cases.items():
        got = [b.text for b in parse_reply_bubbles(raw)[0]]
        check(f"s7_edges_{raw[:12]}", got == want, f"{raw!r} -> {got!r}")


def test_quote_runs_keep_the_inner_text() -> None:
    from itertools import product
    from time import process_time

    from app.reply_parse import strip_quote_edges

    for pair, body, n in product(("《》", "「」", "『』"), ("今天", "I'm", "don’t"), (1, 2, 17)):
        left, right = pair
        title = left + body + right
        for outer in ("“”", "‘’", "''", '""'):
            raw = right * n + outer[0] + title + outer[1] + left * n
            check(f"quote_run_{pair}_{outer}_{body}_{n}", strip_quote_edges(raw) == title, raw)

    raw = "《" * 16_000 + "don’t"
    start = process_time()
    got = strip_quote_edges(raw)
    elapsed = process_time() - start
    check("orphan_chain_text", got == "don’t", got[:20])
    check("orphan_chain_cpu", elapsed < 1, elapsed)


from hypothesis import given
from hypothesis import strategies as st

from tests.suites._properties import CJK, PROPS, cjk_text, property_result


PLAIN = st.text(
    alphabet=st.characters(blacklist_characters="'\"“”‘’「」『』《》 \n", blacklist_categories=("Cs", "Zs", "Cc")),
    min_size=1,
    max_size=15,
)


def test_p4_quote_edges_keep_a_pair() -> None:
    """The parser stripped each quote and title mark at both edges, one by one, so
    "《雨に揺れる》？…" went out as "雨に揺れる》？…"."""
    from app.reply_parse import strip_quote_edges

    print("--- P4: a title or quote pair at a bubble edge stays whole ---")

    @PROPS
    @given(pair=st.sampled_from(["《》", "「」", "『』"]), inner=PLAIN, tail=PLAIN, at_end=st.booleans())
    def prop_pair(pair: str, inner: str, tail: str, at_end: bool) -> None:
        quoted = pair[0] + inner + pair[1]
        text = tail + quoted if at_end else quoted + tail
        out = strip_quote_edges(text)
        assert quoted in out, (text, out)

    @PROPS
    @given(text=st.text(max_size=20))
    def prop_substring(text: str) -> None:
        out = strip_quote_edges(text)
        assert out in text, (text, out)

    check("p4_quote_pair_stays_918", *property_result(prop_pair))
    check("p4_quote_edges_only_remove_918", *property_result(prop_substring))


def test_p5_bubble_limit_keeps_her_words() -> None:
    """A cut to the bubble limit kept the first bubbles and lost the end of her answer.
    Now neighbouring bubbles merge, and a bubble goes only when no merge fits in 200 characters."""
    from app.reply_parse import fit_bubbles

    print("--- P5: the bubble limit merges and keeps each word ---")

    @PROPS
    @given(texts=st.lists(cjk_text, min_size=1, max_size=8), limit=st.integers(min_value=1, max_value=6))
    def prop(texts: list[str], limit: int) -> None:
        fitted = fit_bubbles(texts, [0] * len(texts), limit)
        assert len(fitted.texts) <= max(1, limit), (texts, limit, fitted)
        assert len(texts) == len(fitted.texts) + fitted.merged + fitted.left_out, (texts, fitted)
        if sum(len(t) + 1 for t in texts) <= 200:
            assert fitted.left_out == 0, (texts, limit, fitted)
            joined = " ".join(fitted.texts)
            pos = 0
            for text in texts:
                found = joined.find(text, pos)
                assert found >= 0, ("lost", text, texts, fitted.texts)
                pos = found + len(text)

    @PROPS
    @given(first=cjk_text, second=cjk_text, anchor=st.integers(0, 999), delta=st.integers(1, 999))
    def prop_target(first: str, second: str, anchor: int, delta: int) -> None:
        other = anchor + delta
        pair = [first, second]
        split = fit_bubbles(pair, [0, other], 1, most=2, first_target=anchor)
        assert (split.limit, split.texts, split.quote_ids, split.merged, split.left_out) == (2, pair, [0, other], 0, 0)
        forced = fit_bubbles(pair, [0, other], 1, most=1, first_target=anchor)
        assert (forced.texts, forced.quote_ids, forced.merged, forced.left_out) == ([first + "，" + second], [0], 1, 0)
        same = fit_bubbles(pair, [other, other], 1, most=2, first_target=anchor)
        assert (same.texts, same.quote_ids, same.limit) == ([first + "，" + second], [other], 1)

    check("p5_gate_preserves_the_main_target_516", *property_result(prop_target))
    check("p5_bubble_limit_keeps_words_388_441", *property_result(prop))


def test_a_merge_keeps_two_sentences_apart() -> None:
    """Two merged bubbles went out as "72% 对 61%主要是省电". A unit, a quoted word or a title at the edge of a
    bubble belongs to its sentence, so a comma goes between. A mark that ends a sentence gets no comma."""
    from app.reply_parse import fit_bubbles

    print("--- a merge of two bubbles keeps a mark between two sentences ---")
    word = st.sampled_from(["涨到", "这个", "比较", "昨天看了", "我说"])
    end = st.sampled_from(["", "%", "5%", "100", "v2.0", "Rust", "3℃", "20°", "100+", "C++", "C#", "9€", "“行”", "「行」", "『行』", "《三体》"])
    start = st.sampled_from(["", "3 ", "Python ", "$5 ", "《三体》", "“行”", "「行」", "『行』", "￥5 ", "#1 "])
    closing = st.sampled_from(list("。！？!?，,；;：:…~～、"))

    def merged(first: str, second: str) -> str:
        fitted = fit_bubbles([first, second], [0, 0], 1)
        assert len(fitted.texts) == 1, fitted
        return fitted.texts[0]

    @PROPS
    @given(a=word, tail=end, head=start, b=word)
    def prop_comma(a: str, tail: str, head: str, b: str) -> None:
        got = merged(a + tail, head + b)
        assert got.replace(" ", "") == f"{a}{tail}，{head}{b}".replace(" ", ""), got

    @PROPS
    @given(a=word, mark=closing, b=word)
    def prop_no_second_mark(a: str, mark: str, b: str) -> None:
        got = merged(a + mark, b)
        assert "，" not in got.replace(a + mark, "", 1), got

    check("merge_puts_a_comma_after_a_unit_or_a_quoted_word", *property_result(prop_comma))
    latin = [merged("it is 5%", "not bad"), merged("I use Rust", "Python is fine"), merged("really?", "ok")]
    check("merge_of_latin_text_uses_a_space", latin == ["it is 5% not bad", "I use Rust Python is fine", "really? ok"], latin)
    check("merge_adds_no_mark_after_the_end_of_a_sentence", *property_result(prop_no_second_mark))

    # A comma or a Chinese character directly after a page address becomes a part of the address in the chat.
    page = "https://www.example.org/n/1"
    for second in ("你也看看", "OK 你也看看", "3 点见", "「行」"):
        got = merged(f"看这个 {page}", second)
        check(f"n75_merge_keeps_a_page_address_apart_{second}", got == f"看这个 {page}\n{second}", got)
    check("n75_merge_puts_a_comma_before_a_page_address", merged("看这个", page) == f"看这个，{page}", merged("看这个", page))


def test_p18_synthetic_tags_leave_a_quote() -> None:
    """A quote snippet kept a media tag such as [Photo] or [图片: …], and Telegram refused the quote. A bracket that is not a tag, such as [图书推荐], stays."""
    from app.handlers.quoting import _synthetic_tag_matchers, strip_synthetic_tags

    print("--- P18: media tags of each locale leave a quote; other brackets stay ---")
    bare, prefixes, _, _ = _synthetic_tag_matchers()
    tag = st.one_of(
        st.sampled_from(sorted(bare)).map(lambda t: f"[{t}]"),
        st.builds(lambda p, x: f"[{p}{x}]", st.sampled_from(prefixes), st.text(alphabet=CJK, max_size=6)),
    )

    @PROPS
    @given(before=st.text(alphabet=CJK, max_size=10), tag=tag, after=st.text(alphabet=CJK, max_size=10))
    def prop_tag(before: str, tag: str, after: str) -> None:
        assert strip_synthetic_tags(before + tag + after) == (before + after).strip(), (before + tag + after,)

    @PROPS
    @given(inner=st.text(alphabet=CJK, min_size=1, max_size=6), before=st.text(alphabet=CJK, max_size=6))
    def prop_keep(inner: str, before: str) -> None:
        if inner in bare or any(inner.startswith(p) for p in prefixes):
            return
        text = f"{before}[{inner}]"
        assert strip_synthetic_tags(text) == text, (text,)

    check("p18_media_tag_removed_129", *property_result(prop_tag))
    check("p18_other_bracket_kept_129", *property_result(prop_keep))


def test_many_bubbles_keep_targets_and_order() -> None:
    from time import process_time

    from app.reply_parse import fit_bubbles, parse_reply_bubbles

    pieces = [chr(0x4E00 + i) * 2 for i in range(768)]
    raw = "|||".join(pieces)
    changes: list[str] = []
    start = process_time()
    bubbles, _ = parse_reply_bubbles(raw, max_segments=32, sticker_enabled=False, changes=changes)
    elapsed = process_time() - start
    check("many_kept_text", "，".join(b.text for b in bubbles) == "，".join(pieces))
    check("many_fit_budget", len(bubbles) == 32 and all(len(b.text) <= 200 for b in bubbles) and changes == ["merged:736"], changes)
    check("many_cpu_budget", elapsed < 0.25, elapsed)
    for mark in ("！", "？", "…"):
        for text, expected in [("甲乙丙丁", ["甲乙丙"]), ("甲乙丙丁戊己", ["甲乙丙", "甲乙丙丁戊己"])]:
            raw = "|||".join([mark, "甲乙丙", text, mark])
            out, _ = parse_reply_bubbles(raw, sticker_enabled=False)
            check(f"many_repeats_{mark}_{len(text)}", [b.text for b in out] == [mark, *expected], out)
    for n in range(3, 16):
        ids = [3, 7] * n
        texts = ["甲", "乙"] * n
        fitted = fit_bubbles(texts, ids, n, most=n, first_target=3)
        check(f"many_targets_{n}", len(fitted.texts) == n and fitted.quote_ids[0] == 3
              and "".join(fitted.texts).replace("，", "") == "".join(texts) and fitted.left_out == 0, fitted)


def test_s1_a_quote_with_a_line_break_does_not_reach_the_chat() -> None:
    """The quote of a [[reply:N|...]] directive can have a line break. The directive is removed as a whole and keeps
    its target; a directive that never closes is still cut at the end of its line. (Synthetic text.)"""
    print("\n--- Section 1: a quote with a line break ---")
    from app.reply_parse import parse_reply_bubbles

    for name, raw, want in (
        ("at_the_start", "[[reply:12|第一行\n第二行]]好呀", [("好呀", 12)]),
        ("in_a_later_bubble", "好呀|||[[回复:12|第一行\n第二行]]走吧", [("好呀", 0), ("走吧", 12)]),
        ("one_line", "[[reply:12|第一行]]好呀", [("好呀", 12)]),
        ("and_an_open_bracket", "[[reply:12|看看[图\n第二行]]好呀", [("好呀", 12)]),
        ("never_closed", "好呀 [[reply:12|第一行\n走吧", [("好呀", 0), ("走吧", 0)]),
        ("open_before_a_closed_one", "好呀 [[felt\n走吧[[reply:13]]", [("好呀", 0), ("走吧", 13)]),
    ):
        bubbles, _ = parse_reply_bubbles(raw, sticker_enabled=False)
        got = [(bubble.text, bubble.quote_id) for bubble in bubbles]
        check(f"s1_quote_line_break_{name}", got == want, got)



def _focused_reply(chat_id, turns, answer="好的", *, earlier=(), stream=False, llm=None, bot=None,
                   store=None, delay=0.0, **over):
    """Run one reply through `core._flush` and return the sent targets and stored anchors."""
    from tests.doubles import replykit as kit

    settings = kit.settings(
        owner_ids=frozenset({111}), allowed_chat_ids=frozenset({chat_id}), allow_any_chat=False,
        segment_delay_min=delay, segment_delay_max=delay, sticker_enabled=False, stream_enabled=stream,
        reply_delay_enabled=False, **over,
    )
    out = kit.reply_once(
        settings, kit.chat(chat_id, None if chat_id > 0 else "Game Hall"), turns, earlier=earlier,
        llm=llm or kit.FakeLLM(answer), bot=bot or kit.FakeBot(bot_id=999), bot_id=999, rows_of=(chat_id,),
        store=store,
    )
    shown = [
        int(getattr(s.kwargs.get("reply_parameters"), "message_id", 0)
            or s.kwargs.get("reply_to_message_id") or 0)
        for s in out.bot.sends
    ]
    stored = [int(r.get("reply_to_id") or 0) for r in out.rows[chat_id]
              if int(r.get("message_id") or 0) >= 9000]
    return SimpleNamespace(out=out, shown=shown, stored=stored)


def test_focused_segment_anchor_handover() -> None:
    """A stronger text match on a later bubble cannot take a valid mark from the first."""
    print("\n--- Focused: an explicit target stays on its bubble ---")
    import time

    store = Store(":memory:")
    try:
        chat = -100701
        now = time.time()
        store.messages._add(chat, 222, "Mio", "周末去哪里爬山比较好", kind="chat", message_id=7001, ts=now - 30)
        store.messages._add(chat, 333, "Ren", "有人知道火锅店几点关门吗", kind="chat", message_id=7002, ts=now - 20)
        store.messages._add(chat, 222, "Mio", "明天见", kind="chat", message_id=7003, ts=now - 10)
        anchors = resolve_segment_anchors(
            chat_id=chat, store=store,
            segments=["周末爬山的话去西山比较好", "火锅店一般十点关门"],
            default_anchor=7003, bot_id=999, explicit_ids=[7002, 0],
        )
        check("focused_mark_stays_on_first_bubble", anchors == [7002, 0], repr(anchors))
    finally:
        store.close()


def test_focused_segment0_anchor_isolation() -> None:
    """Segment 0 keeps the earlier message it matches, and a later segment claims the default anchor."""
    print("\n--- Focused: segment-0 anchor isolation ---")
    import time

    store = Store(":memory:")
    try:
        chat = -100702
        now = time.time()
        store.messages._add(chat, 222, "Mio", "周末去哪里爬山 pc", kind="chat", message_id=8001, ts=now - 30)
        store.messages._add(chat, 333, "Ren", "有人知道火锅店几点关门吗", kind="chat", message_id=8002, ts=now - 20)
        anchors = resolve_segment_anchors(
            chat_id=chat, store=store,
            segments=["check pc", "火锅店一般十点关门"],
            default_anchor=8002, bot_id=999,
        )
        check("focused_seg0_weak_match_stays_plain", anchors == [0, 8002], repr(anchors))
        anchors = resolve_segment_anchors(
            chat_id=chat, store=store,
            segments=["周末爬山记得带水", "火锅店一般十点关门"],
            default_anchor=8002, bot_id=999,
        )
        check("focused_seg0_keeps_semantic_anchor", anchors[0] == 8001, repr(anchors))
        check("focused_later_seg_claims_default_anchor", anchors[1] == 8002, repr(anchors))
    finally:
        store.close()


def test_focused_pure_media_keeps_its_anchor() -> None:
    """A pure-media turn with a valid message_id replies to itself, not to the last text message."""
    print("\n--- Focused: pure media keeps its anchor ---")
    from tests.doubles import replykit as kit

    chat = -100703
    got = _focused_reply(
        chat, [kit.turn("", 333, "Ren", message_id=8301)],
        earlier=[kit.Row(222, "Mio", "周末去哪里爬山比较好", message_id=8300, ago=30)],
    )
    check("focused_media_turn_replies_to_its_own_message", got.shown == [8301], str(got.shown))
    check("focused_media_turn_stored_anchor_is_its_own", got.stored == [8301], str(got.stored))


def test_focused_sticker_quote_and_frozen_anchor() -> None:
    """A sticker turn keeps its own anchor, and a streamed first bubble keeps the anchor it sent with."""
    print("\n--- Focused: sticker quote and frozen anchor ---")
    import time

    from app.handlers import core
    from app.handlers.anchors import Anchor, choose_anchor
    from tests.doubles import replykit as kit

    chat = -100704
    sticker = SimpleNamespace(emoji="🙂", file_unique_id="focused-sticker", set_name="focused-set")
    got = _focused_reply(
        chat, [kit.turn("", 333, "Ren", message_id=8201, sticker=sticker)],
        earlier=[kit.Row(222, "Mio", "周末去哪里爬山比较好", message_id=8200, ago=30)],
    )
    check("focused_sticker_turn_replies_to_its_own_message", got.shown == [8201], str(got.shown))
    check("focused_sticker_turn_stored_anchor_is_its_own", got.stored == [8201], str(got.stored))

    store = Store(":memory:")
    try:
        now = time.time()
        store.messages._add(chat, 222, "Mio", "周末去哪里爬山比较好", kind="chat", message_id=8200, ts=now - 30)
        settings = kit.settings(owner_ids=frozenset({111}), allowed_chat_ids=frozenset({chat}),
                                allow_any_chat=False)
        ctx = core.AppContext(store=store, llm=None, memory=None, settings=settings, bot_id=999,
                              bot_name="Nami")
        message = kit.fake_message("你还记得吗", kit.chat(chat, "Game Hall"), 222, "Mio", message_id=8202)
        turn = core.PendingTurn(message=message, row_id=8202, direct=True, quote=None, media_kind="",
                                text="你还记得吗", stored="你还记得吗", at=now)
        start = Anchor(8202, "你还记得吗", "this_turn")
        picked = choose_anchor(
            ctx.store, ctx.bot_id, message, start, turns=[turn], segments=["周末爬山的话去西山比较好"],
            quote_ref=("history", 8200, "周末去哪里爬山比较好"), direct=True, streamed=True,
        )
        check("focused_streamed_first_bubble_keeps_anchor", picked.message_id == 8202, str(picked))
    finally:
        store.close()


def test_focused_direct_mention_gate_requeues() -> None:
    """A direct mention held by cooldown or the hourly cap goes back to pending with a retry delay."""
    print("\n--- Focused: direct mention gate requeues ---")
    import time

    from app.handlers import core, gates
    from app.pacing import Pacing
    from tests.doubles import replykit as kit

    chat = -100705
    store = Store(":memory:")
    try:
        settings = kit.settings(
            owner_ids=frozenset({111}), allowed_chat_ids=frozenset({chat}), allow_any_chat=False,
            direct_cooldown=60, direct_hourly_cap=2, cost_budget_daily=0.0,
        )
        ctx = core.AppContext(store=store, llm=None, memory=None, settings=settings, bot_id=999,
                              bot_name="Nami")
        bot = kit.FakeBot(bot_id=999)
        turns = [SimpleNamespace(message=SimpleNamespace(message_id=8601))]

        state = core.ChatState(_pacing=Pacing(last_reply=time.time(), direct_hour_count=1))
        requeued: list[tuple[list, float]] = []

        def requeue(turns_arg, delay):
            requeued.append((list(turns_arg), delay))

        gate = asyncio.run(gates.gate_batch(ctx, bot, chat, state, turns, direct=True, requeue=requeue))
        check("focused_cooldown_waits_for_direct_mention",
              gate.allowed is False and gate.rule == "cooldown", str(gate))
        check("focused_cooldown_requeues_the_batch",
              len(requeued) == 1 and 0.0 < requeued[0][1] <= gates.REQUEUE_MAX_DELAY, str(requeued))

        state2 = core.ChatState(_pacing=Pacing(last_reply=time.time() - 3600, hour_start=time.time(),
                                               direct_hour_count=2))
        requeued2: list[tuple[list, float]] = []

        def requeue2(turns_arg, delay):
            requeued2.append((list(turns_arg), delay))

        gate2 = asyncio.run(gates.gate_batch(ctx, bot, chat, state2, turns, direct=True, requeue=requeue2))
        check("focused_hourly_limit_waits_for_direct_mention",
              gate2.allowed is False and gate2.rule == "hourly_limit", str(gate2))
        check("focused_hourly_limit_requeues_the_batch",
              len(requeued2) == 1 and 0.0 < requeued2[0][1] <= gates.REQUEUE_MAX_DELAY, str(requeued2))
    finally:
        store.close()


def main() -> int:
    test_many_bubbles_keep_targets_and_order()
    test_p4_quote_edges_keep_a_pair()
    test_p5_bubble_limit_keeps_her_words()
    test_a_merge_keeps_two_sentences_apart()
    test_p18_synthetic_tags_leave_a_quote()
    print("=== Domain Test Suite: Quotes and Anchors (test_suite_quotes.py) ===")
    test_quote_runs_keep_the_inner_text()
    test_s1_segment_quote_ids_parsing()
    test_s1_a_quote_with_a_line_break_does_not_reach_the_chat()
    test_s2_code_block_folding_and_clip()
    test_s3_self_reply_prevention()
    test_stream_keeps_the_first_spaced_bubble()
    test_s3_streamer_preflight_calibration_with_recent_messages()
    test_s4_a_price_or_a_day_in_brackets()
    test_s4_media_tags_recognised_in_every_locale()
    test_s5_old_message_is_never_a_segment_target()
    test_s6_a_poll_reads_as_one_line()
    test_s7_quote_marks_at_the_edge_of_a_bubble()
    test_focused_segment_anchor_handover()
    test_focused_segment0_anchor_isolation()
    test_focused_pure_media_keeps_its_anchor()
    test_focused_sticker_quote_and_frozen_anchor()
    test_focused_direct_mention_gate_requeues()

    print(f"\nQUOTES DOMAIN SUITE FINISHED: PASS={PASS}, FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
