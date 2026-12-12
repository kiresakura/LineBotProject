"""從一句話抽出訂位欄位：規則解析（預設）與 AI 解析（選配，失敗時退回規則）"""

import json
from datetime import datetime

import pytest

from support_bot.booking_parser import (
    AiParser,
    Draft,
    RuleParser,
    chinese_number,
    extract_json,
    has_booking_intent,
    wants_to_quit,
)

# 2026-11-03 是星期二
TUESDAY_20 = datetime(2026, 11, 3, 20, 0)


@pytest.fixture
def parser(venue):
    return RuleParser(venue)


@pytest.mark.parametrize('text, expected', [
    ('想訂包廂', True),
    ('我要訂位', True),
    ('可以預約嗎', True),
    ('週末可以包場辦生日派對嗎？', False),   # 包場不是包廂，不要搶走原本的轉真人流程
    ('營業到幾點？', False),
])
def test_booking_intent(text, expected):
    assert has_booking_intent(text) is expected


@pytest.mark.parametrize('text, expected', [
    ('取消', True),
    ('不訂了', True),
    ('取消 ABC123', True),
    ('時間可以改嗎', False),
])
def test_wants_to_quit(text, expected):
    assert wants_to_quit(text) is expected


@pytest.mark.parametrize('text, expected', [
    ('六', 6), ('十', 10), ('十二', 12), ('二十', 20), ('兩', 2), ('abc', None), ('', None),
])
def test_chinese_number(text, expected):
    assert chinese_number(text) == expected


# ── 一句話訂位 ──────────────────────────────────────────────

def test_parses_a_complete_request_in_one_sentence(parser):
    draft = parser.parse('週五晚上9點 6個人 想要包廂', TUESDAY_20)

    assert draft == Draft(date='2026-11-06', time='21:00', party_size=6)
    assert draft.missing() == ()


def test_party_size_right_after_the_hour_is_not_read_as_minutes(parser):
    """「晚上9點 6個人」的 6 是人數；正規表示式貪心的話會變成 21:06"""
    draft = parser.parse('晚上9點 6個人', TUESDAY_20)

    assert (draft.time, draft.party_size) == ('21:00', 6)


@pytest.mark.parametrize('text, expected_time', [
    ('晚上9點', '21:00'),
    ('九點半', '21:30'),
    ('晚上9點30分', '21:30'),
    ('21:30', '21:30'),
    ('十點', '22:00'),
    ('9點', '21:00'),              # 夜店的「9 點」就是晚上，白天店沒開
    ('凌晨1點', '01:00'),
    ('凌晨2點半', '02:30'),
])
def test_parses_time(parser, text, expected_time):
    assert parser.parse(f'訂位 {text} 4位', TUESDAY_20).time == expected_time


@pytest.mark.parametrize('text, expected_date', [
    ('今晚', '2026-11-03'),
    ('明天', '2026-11-04'),
    ('後天', '2026-11-05'),
    ('週五', '2026-11-06'),
    ('星期六', '2026-11-07'),
    ('下週五', '2026-11-13'),
    ('11/8', '2026-11-08'),
    ('11月8日', '2026-11-08'),
])
def test_parses_date(parser, text, expected_date):
    assert parser.parse(f'{text}晚上9點 4位 訂位', TUESDAY_20).date == expected_date


@pytest.mark.parametrize('text, expected_size', [
    ('6個人', 6), ('6人', 6), ('4位', 4), ('我們六個', 6), ('十二人', 12), ('沒講人數', None),
])
def test_parses_party_size(parser, text, expected_size):
    assert parser.parse(f'訂位 晚上9點 {text}', TUESDAY_20).party_size == expected_size


def test_parses_room_by_name(parser):
    draft = parser.parse('訂位 今晚9點 4位 要星港廳', TUESDAY_20)

    assert draft.room_id == 'A'


def test_vip_request_picks_the_vip_room(parser):
    draft = parser.parse('訂位 今晚9點 4位 VIP包廂', TUESDAY_20)

    assert (draft.room_id, draft.vip) == ('V', True)


# ── 跨午夜的營業日慣例 ──────────────────────────────────────

def test_late_night_hours_belong_to_that_evening_session(parser, venue):
    """「週六凌晨1點」指的是週六晚上那一場的凌晨，實際日期落在週日，營業日算週六"""
    draft = parser.parse('週六凌晨1點 4人 訂位', TUESDAY_20)

    assert draft.date == '2026-11-08'
    assert venue.business_day(draft.starts_at()) == datetime(2026, 11, 7).date()


def test_tonight_after_midnight_still_means_the_current_session(parser):
    """凌晨 1 點的客人說「今晚」，指的還是正在進行的這一場"""
    draft = parser.parse('今晚3點前還有包廂嗎 4人 訂位', datetime(2026, 11, 4, 1, 0))

    assert draft.date == '2026-11-04'       # 營業日 11/03 的凌晨


# ── 多欄位的合併與缺漏 ──────────────────────────────────────

def test_merge_fills_in_missing_fields():
    first = Draft(date='2026-11-06', party_size=6)

    merged = first.merge(Draft(time='21:00'))

    assert merged == Draft(date='2026-11-06', time='21:00', party_size=6)


def test_merge_lets_a_new_value_replace_an_old_one():
    first = Draft(date='2026-11-06', time='21:00', party_size=6)

    merged = first.merge(Draft(time='21:30'))

    assert merged.time == '21:30'


def test_missing_lists_fields_in_asking_order():
    assert Draft().missing() == ('date', 'time', 'party_size')
    assert Draft(date='2026-11-06').missing() == ('time', 'party_size')


def test_draft_survives_a_round_trip_through_json():
    draft = Draft(date='2026-11-06', time='21:00', party_size=8, room_id='V', vip=True)

    assert Draft.from_dict(json.loads(json.dumps(draft.to_dict()))) == draft


# ── 選配的 AI 解析 ──────────────────────────────────────────

class FakeClient:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def complete(self, messages):
        self.calls.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_ai_parser_uses_the_model_output(parser):
    client = FakeClient('{"date": "2026-11-20", "time": "22:30", "party_size": 9, "room": "夜航 VIP"}')

    draft = AiParser(client, parser).parse('下個月二十號晚上十點半，九個人，要最大那間', TUESDAY_20)

    assert draft == Draft(date='2026-11-20', time='22:30', party_size=9, room_id='V', vip=True)


def test_ai_parser_prompt_carries_the_current_time_and_rooms(parser):
    client = FakeClient('{"date": null, "time": null, "party_size": null, "room": null}')

    AiParser(client, parser).parse('訂位', TUESDAY_20)

    prompt = client.calls[0][1]['content']
    assert '2026-11-03 20:00' in prompt
    assert '星港廳' in prompt and '夜航 VIP' in prompt


def test_ai_parser_tolerates_a_code_fence(parser):
    client = FakeClient('```json\n{"date": "2026-11-06", "time": "21:00", "party_size": 6}\n```')

    draft = AiParser(client, parser).parse('週五晚上九點六個人', TUESDAY_20)

    assert draft == Draft(date='2026-11-06', time='21:00', party_size=6)


def test_ai_parser_falls_back_to_rules_when_the_call_fails(parser):
    client = FakeClient(TimeoutError('連不上'))

    draft = AiParser(client, parser).parse('週五晚上9點 6個人 訂位', TUESDAY_20)

    assert draft == Draft(date='2026-11-06', time='21:00', party_size=6)


def test_ai_parser_falls_back_when_the_reply_is_not_json(parser):
    client = FakeClient('我幫您看看喔')

    draft = AiParser(client, parser).parse('週五晚上9點 6個人 訂位', TUESDAY_20)

    assert draft.date == '2026-11-06'


def test_ai_parser_ignores_an_invalid_date_but_keeps_valid_fields(parser):
    client = FakeClient('{"date": "2026-02-30", "time": "25:00", "party_size": 7, "room": null}')

    draft = AiParser(client, parser).parse('週五晚上9點 6個人 訂位', TUESDAY_20)

    assert (draft.date, draft.time) == ('2026-11-06', '21:00')   # 退回規則解析
    assert draft.party_size == 7                                  # 人數格式正確就採用


def test_ai_parser_ignores_an_unknown_room_name(parser):
    client = FakeClient('{"date": "2026-11-06", "time": "21:00", "party_size": 6, "room": "總統套房"}')

    draft = AiParser(client, parser).parse('訂位', TUESDAY_20)

    assert draft.room_id is None


def test_ai_parser_rejects_an_out_of_range_party_size(parser):
    client = FakeClient('{"date": null, "time": null, "party_size": 9999, "room": null}')

    draft = AiParser(client, parser).parse('訂位 今晚9點 4位', TUESDAY_20)

    assert draft.party_size == 4


@pytest.mark.parametrize('content', ['沒有大括號', '', '] ['])
def test_extract_json_rejects_a_reply_without_an_object(content):
    with pytest.raises(ValueError):
        extract_json(content)
