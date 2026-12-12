"""
從客人的一句話抽出訂位欄位：日期、時間、人數、指定包廂

預設用規則解析（RuleParser），離線、沒有 API key 也能完整運作。
設定 AI_ENABLED=true 時改用 AiParser（OpenAI 相容的 Chat Completions），
沿用 ai.py 既有的開關與用戶端；AI 回傳的欄位一律再經過規則層的同一套驗證，
抽不出來或格式不對就退回規則解析，不會讓模型決定能不能訂位。

夜生活場館的時間慣例：營業到隔日凌晨，所以「週五凌晨 1 點」指的是
週五晚上那一場的凌晨，日期會落在星期六，但算在週五的營業日。
"""

import json
import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

WEEKDAY_WORDS = {
    '一': 0, '二': 1, '三': 2, '四': 3, '五': 4, '六': 5, '日': 6, '天': 6,
    '1': 0, '2': 1, '3': 2, '4': 3, '5': 4, '6': 5, '7': 6,
}
CHINESE_DIGITS = {'零': 0, '一': 1, '二': 2, '兩': 2, '三': 3, '四': 4, '五': 5,
                  '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}

# 下午／晚上／凌晨這類詞會改變「9 點」指的是哪個小時
EVENING_WORDS = ('晚上', '晚間', '傍晚', '下午', 'pm', 'PM')
LATE_NIGHT_WORDS = ('凌晨', '半夜', '深夜')

INTENT_WORDS = ('訂位', '訂包廂', '包廂', '訂桌', '預約', '訂位子', '留位')
CANCEL_WORDS = ('取消', '不訂了', '算了', '不用了')

ROOM_HINT_VIP = ('vip', 'VIP', 'Vip')


@dataclass(frozen=True)
class Draft:
    """訂位對話的狀態；欄位為 None 代表還沒問到"""
    date: str = None          # 'YYYY-MM-DD'（場館當地日期，凌晨場次已換算成實際日期）
    time: str = None          # 'HH:MM'
    party_size: int = None
    room_id: str = None       # 客人指定的包廂；None 代表交給系統排
    vip: bool = False         # 客人說要 VIP，但沒指名哪一間

    def merge(self, other: 'Draft') -> 'Draft':
        """用新訊息抽到的欄位補上或覆蓋舊的"""
        return Draft(
            date=other.date or self.date,
            time=other.time or self.time,
            party_size=other.party_size or self.party_size,
            room_id=other.room_id or self.room_id,
            vip=other.vip or self.vip,
        )

    def missing(self) -> tuple:
        return tuple(field for field in ('date', 'time', 'party_size') if getattr(self, field) is None)

    def starts_at(self) -> datetime:
        return datetime.strptime(f'{self.date} {self.time}', '%Y-%m-%d %H:%M')

    def to_dict(self) -> dict:
        return {'date': self.date, 'time': self.time, 'party_size': self.party_size,
                'room_id': self.room_id, 'vip': self.vip}

    @classmethod
    def from_dict(cls, data: dict) -> 'Draft':
        return cls(
            date=data.get('date'), time=data.get('time'), party_size=data.get('party_size'),
            room_id=data.get('room_id'), vip=bool(data.get('vip', False)),
        )


def has_booking_intent(text: str) -> bool:
    return any(word in text for word in INTENT_WORDS)


def wants_to_quit(text: str) -> bool:
    stripped = text.strip()
    return any(stripped == word or stripped.startswith(word) for word in CANCEL_WORDS)


def chinese_number(text: str):
    """把「六」「十」「十二」「二十」轉成數字；看不懂時回傳 None"""
    if not text or any(char not in CHINESE_DIGITS for char in text):
        return None
    if '十' not in text:
        total = 0
        for char in text:
            total = total * 10 + CHINESE_DIGITS[char]
        return total
    head, _, tail = text.partition('十')
    return (CHINESE_DIGITS[head] if head else 1) * 10 + (CHINESE_DIGITS[tail] if tail else 0)


class RuleParser:
    """只用規則與正規表示式解析，不連網路"""

    def __init__(self, venue):
        self.venue = venue

    def parse(self, text: str, now: datetime) -> Draft:
        """now 為場館當地時間（不帶時區），用來解析「今晚」「明天」這類相對日期"""
        day, late_night = self.parse_day(text, now)
        clock = self.parse_time(text)
        # 跨午夜的場館：凌晨時段屬於前一天晚上那一場，實際日期要加一天
        crosses_midnight = self.venue.close_time <= self.venue.open_time
        if day is not None and clock is not None and crosses_midnight \
                and (late_night or clock <= self.venue.close_time):
            day = day + timedelta(days=1)
        return Draft(
            date=day.strftime('%Y-%m-%d') if day else None,
            time=clock.strftime('%H:%M') if clock else None,
            party_size=self.parse_party_size(text),
            room_id=self.parse_room(text),
            vip=any(word in text for word in ROOM_HINT_VIP),
        )

    def parse_day(self, text: str, now: datetime):
        """
        回傳 (營業日, 是否明說凌晨)
        「今天／今晚」用目前的營業日，所以凌晨 1 點問「今晚」指的還是同一場
        """
        late_night = any(word in text for word in LATE_NIGHT_WORDS)
        today = self.venue.business_day(now)

        if '今' in text:
            return today, late_night
        if '明天' in text or '明晚' in text:
            return today + timedelta(days=1), late_night
        if '後天' in text:
            return today + timedelta(days=2), late_night

        matched = re.search(r'(下)?\s*(?:個)?\s*(?:星期|週|周|禮拜)([一二三四五六日天1-7])', text)
        if matched:
            target = WEEKDAY_WORDS[matched.group(2)]
            ahead = (target - today.weekday()) % 7
            if matched.group(1):  # 「下週五」：再往後一週
                ahead += 7
            return today + timedelta(days=ahead), late_night

        matched = re.search(r'(\d{1,2})\s*[/\-月]\s*(\d{1,2})', text)
        if matched:
            month, day = int(matched.group(1)), int(matched.group(2))
            for year in (now.year, now.year + 1):
                try:
                    candidate = datetime(year, month, day).date()
                except ValueError:
                    return None, late_night
                if candidate >= today:
                    return candidate, late_night
            return None, late_night
        return None, late_night

    def parse_time(self, text: str):
        """回傳 time；抽不到時回傳 None。會依「晚上／凌晨」把 12 小時制換成 24 小時制"""
        hour = minute = None

        matched = re.search(r'(\d{1,2})\s*[:：]\s*(\d{2})', text)
        if matched:
            hour, minute = int(matched.group(1)), int(matched.group(2))
        else:
            # 分鐘緊接在「點」後面，中間不留空白：「晚上9點 6個人」的 6 是人數，不是 6 分；
            # 沒有「分」字的數字後面若接人數單位（6個人）也不算分鐘
            matched = re.search(
                r'(\d{1,2}|[零一二兩三四五六七八九十]+)\s*點(半|\d{1,2}\s*分|\d{1,2}(?![人位個]))?', text
            )
            if matched:
                hour = int(matched.group(1)) if matched.group(1).isdigit() else chinese_number(matched.group(1))
                tail = matched.group(2)
                minute = 30 if tail == '半' else int(re.sub(r'\D', '', tail) or 0) if tail else 0
        if hour is None or minute is None or not (0 <= hour <= 24 and 0 <= minute < 60):
            return None

        evening = any(word in text for word in EVENING_WORDS)
        late_night = any(word in text for word in LATE_NIGHT_WORDS)
        if hour == 24:
            hour = 0
        elif evening and hour < 12:
            hour += 12
        elif late_night and hour == 12:
            hour = 0
        elif not evening and not late_night and hour < 12 and hour > self.venue.close_time.hour:
            # 沒有講上下午、而且那個時間店沒開：夜店的「9 點」就是晚上 9 點
            hour += 12
        return datetime(2000, 1, 1, hour % 24, minute).time()

    def parse_party_size(self, text: str):
        matched = re.search(r'(\d{1,3}|[零一二兩三四五六七八九十]+)\s*(?:個人|位|人|大人)', text)
        if not matched:
            matched = re.search(r'我們\s*(\d{1,3}|[零一二兩三四五六七八九十]+)\s*個', text)
        if not matched:
            return None
        value = matched.group(1)
        size = int(value) if value.isdigit() else chinese_number(value)
        return size if size and 0 < size <= 200 else None

    def parse_room(self, text: str):
        room = self.venue.room_by_name(text)
        if room:
            return room.id
        if any(word in text for word in ROOM_HINT_VIP):
            vip = next((room for room in self.venue.rooms if room.vip), None)
            return vip.id if vip else None
        return None


AI_SYSTEM_PROMPT = (
    '你是夜間娛樂場館的訂位助理，負責從客人的訊息抽出訂位欄位。\n'
    '只輸出一個 JSON 物件，不要加說明或程式碼區塊，欄位如下（抽不到就填 null）：\n'
    '{"date": "YYYY-MM-DD", "time": "HH:MM", "party_size": 整數, "room": "包廂名稱或 null"}\n'
    'time 一律用 24 小時制。場館營業到隔日凌晨，凌晨時段的 date 要寫實際日期（隔天）。\n'
    '客人沒有明確提到的欄位必須填 null，不可以自行猜測或補上預設值。'
)


class AiParser:
    """用 OpenAI 相容 API 抽欄位；失敗或格式不對時退回規則解析"""

    def __init__(self, client, rules: RuleParser):
        self.client = client  # 需要有 complete(messages) -> str，與 ai.py 的用戶端相同
        self.rules = rules

    def parse(self, text: str, now: datetime) -> Draft:
        fallback = self.rules.parse(text, now)
        try:
            content = self.client.complete(self.build_messages(text, now))
            data = json.loads(extract_json(content))
        except Exception:
            logger.exception('AI 抽取訂位欄位失敗，改用規則解析')
            return fallback
        return self.merge_ai_fields(data, fallback)

    def build_messages(self, text: str, now: datetime) -> list:
        rooms = '、'.join(f'{room.name}（{room.capacity} 人{"，VIP" if room.vip else ""}）'
                          for room in self.rules.venue.rooms)
        context = (
            f'現在是 {now:%Y-%m-%d %H:%M}（{"一二三四五六日"[now.weekday()]}）。\n'
            f'營業時間 {self.rules.venue.open_time:%H:%M}–{self.rules.venue.close_time:%H:%M}（跨午夜）。\n'
            f'包廂：{rooms}。'
        )
        return [
            {'role': 'system', 'content': AI_SYSTEM_PROMPT},
            {'role': 'user', 'content': f'{context}\n\n客人的訊息：{text}'},
        ]

    def merge_ai_fields(self, data: dict, fallback: Draft) -> Draft:
        """逐欄位驗證 AI 的輸出；不合格的欄位用規則解析的結果"""
        if not isinstance(data, dict):
            return fallback

        draft = fallback
        day, clock = data.get('date'), data.get('time')
        if isinstance(day, str) and isinstance(clock, str):
            try:
                datetime.strptime(f'{day} {clock}', '%Y-%m-%d %H:%M')
                draft = replace(draft, date=day, time=clock)
            except ValueError:
                logger.warning('AI 回傳的日期時間格式不對：%r %r', day, clock)

        size = data.get('party_size')
        if isinstance(size, int) and 0 < size <= 200:
            draft = replace(draft, party_size=size)

        name = data.get('room')
        if isinstance(name, str) and name.strip():
            room = self.rules.venue.room_by_name(name)
            if room:
                draft = replace(draft, room_id=room.id, vip=draft.vip or room.vip)
        return draft


def extract_json(content: str) -> str:
    """從模型的回覆裡取出第一個 JSON 物件（容忍前後多餘的文字或 ``` 區塊）"""
    if not isinstance(content, str):
        raise ValueError('AI 沒有回傳文字內容')
    start, end = content.find('{'), content.rfind('}')
    if start < 0 or end < start:
        raise ValueError(f'AI 的回覆裡沒有 JSON：{content[:80]!r}')
    return content[start:end + 1]
