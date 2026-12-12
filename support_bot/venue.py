"""
場館設定（預設 config/venue.yaml）：包廂清單、營業時段、時間刻度與訂金規則

夜生活場館營業跨午夜，所以這裡的時間一律以「營業日」為單位：
19:00–03:00 的場次中，凌晨 01:00 算在前一天的營業日，店長看的「今晚」才會是一整場。
場館時間在程式內用「不帶時區的當地時間」處理，寫進資料庫時存成「YYYY-MM-DD HH:MM」，
與既有 handoff_requests.created_at 的存法一致。
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import yaml

MINUTE_FORMAT = '%Y-%m-%d %H:%M'
DAY_FORMAT = '%Y-%m-%d'


@dataclass(frozen=True)
class Room:
    id: str
    name: str
    capacity: int
    vip: bool = False

    @property
    def label(self) -> str:
        return f'{self.name}（{self.capacity} 人{"，VIP" if self.vip else ""}）'


@dataclass(frozen=True)
class DepositRule:
    party_size_from: int
    per_person: int
    vip_minimum: int

    def amount(self, party_size: int, room: Room) -> int:
        """回傳這筆訂位要收的訂金；不需要訂金時回傳 0"""
        if party_size < self.party_size_from and not room.vip:
            return 0
        return max(self.per_person * party_size, self.vip_minimum if room.vip else 0)


@dataclass(frozen=True)
class Venue:
    name: str
    timezone: ZoneInfo
    open_time: time
    close_time: time
    slot_minutes: int
    cleaning_buffer_minutes: int
    default_duration_minutes: int
    deposit: DepositRule
    rooms: tuple

    def room(self, room_id: str):
        return next((room for room in self.rooms if room.id == room_id), None)

    def room_by_name(self, text: str):
        """訊息裡提到包廂名稱時找出該包廂（例如「星港廳」）"""
        return next((room for room in self.rooms if room.name and room.name in text), None)

    def local_now(self, moment: datetime) -> datetime:
        """把帶時區的時間轉成場館當地的不帶時區時間"""
        return moment.astimezone(self.timezone).replace(tzinfo=None)

    def session_start(self, day: date) -> datetime:
        """營業日 day 的開店時間"""
        return datetime.combine(day, self.open_time)

    def session_end(self, day: date) -> datetime:
        """營業日 day 的打烊時間；跨午夜時落在隔天"""
        end = datetime.combine(day, self.close_time)
        if self.close_time <= self.open_time:
            end += timedelta(days=1)
        return end

    def business_day(self, moment: datetime) -> date:
        """這個當地時間屬於哪一個營業日；打烊前的凌晨算前一天"""
        if self.close_time <= self.open_time and moment.time() < self.close_time:
            return (moment - timedelta(days=1)).date()
        return moment.date()

    def is_open_at(self, moment: datetime) -> bool:
        """當地時間 moment 是否在營業時段內"""
        day = self.business_day(moment)
        return self.session_start(day) <= moment < self.session_end(day)

    def fits(self, moment: datetime, duration_minutes: int = None) -> bool:
        """這個起始時間加上時長是否完整落在同一場次內（不會做到打烊後）"""
        duration = duration_minutes or self.default_duration_minutes
        if not self.is_open_at(moment):
            return False
        return moment + timedelta(minutes=duration) <= self.session_end(self.business_day(moment))

    def aligned(self, moment: datetime) -> bool:
        """起始時間是否對齊時間刻度（例如 30 分鐘刻度只接受整點與半點）"""
        return moment.minute % self.slot_minutes == 0 and moment.second == 0 and moment.microsecond == 0

    def slots(self, starts_at: datetime, duration_minutes: int = None) -> tuple:
        """
        這筆訂位要佔用的時間格（含換場清潔緩衝）
        緩衝只加在結束之後：上一組 19:00–21:00 會佔到 21:00 那一格，下一組最早 21:30 進場。
        """
        duration = duration_minutes or self.default_duration_minutes
        step = timedelta(minutes=self.slot_minutes)
        last = starts_at + timedelta(minutes=duration + self.cleaning_buffer_minutes)
        result, moment = [], starts_at
        while moment < last:
            result.append(moment)
            moment += step
        return tuple(result)

    def session_slots(self, day: date) -> tuple:
        """營業日 day 的所有時間格，供看板畫時間軸使用"""
        step = timedelta(minutes=self.slot_minutes)
        end = self.session_end(day)
        result, moment = [], self.session_start(day)
        while moment < end:
            result.append(moment)
            moment += step
        return tuple(result)

    def rooms_fitting(self, party_size: int) -> tuple:
        """容得下這組人數的包廂，小的優先（不浪費大包廂）"""
        return tuple(sorted(
            (room for room in self.rooms if room.capacity >= party_size),
            key=lambda room: (room.capacity, room.id),
        ))


def load_venue(path) -> Venue:
    """讀取場館設定檔；格式錯誤時在啟動階段就丟出 ValueError"""
    with open(path, encoding='utf-8') as file:
        data = yaml.safe_load(file) or {}

    rooms = []
    for index, item in enumerate(data.get('rooms') or [], start=1):
        if not isinstance(item, dict) or not item.get('id') or not item.get('capacity'):
            raise ValueError(f'{path}：rooms 第 {index} 筆需要 id 與 capacity')
        room_id = str(item['id'])
        if any(room.id == room_id for room in rooms):
            raise ValueError(f'{path}：包廂 id「{room_id}」重複')
        rooms.append(Room(
            id=room_id,
            name=str(item.get('name') or room_id).strip(),
            capacity=int(item['capacity']),
            vip=bool(item.get('vip', False)),
        ))
    if not rooms:
        raise ValueError(f'{path}：至少要有一間包廂')

    slot_minutes = int(data.get('slot_minutes', 30))
    if slot_minutes <= 0 or 60 % slot_minutes:
        raise ValueError(f'{path}：slot_minutes 需為能整除 60 的正整數，收到 {slot_minutes}')

    for key in ('cleaning_buffer_minutes', 'default_duration_minutes'):
        minutes = int(data.get(key, 0) or 0)
        if minutes % slot_minutes:
            raise ValueError(f'{path}：{key} 需為 slot_minutes（{slot_minutes}）的倍數，收到 {minutes}')

    deposit = data.get('deposit') or {}
    return Venue(
        name=str(data.get('name') or '本店').strip(),
        timezone=ZoneInfo(data.get('timezone', 'Asia/Taipei')),
        open_time=parse_time(data.get('open'), f'{path} open'),
        close_time=parse_time(data.get('close'), f'{path} close'),
        slot_minutes=slot_minutes,
        cleaning_buffer_minutes=int(data.get('cleaning_buffer_minutes', 0) or 0),
        default_duration_minutes=int(data.get('default_duration_minutes', 120)),
        deposit=DepositRule(
            party_size_from=int(deposit.get('party_size_from', 8)),
            per_person=int(deposit.get('per_person', 0) or 0),
            vip_minimum=int(deposit.get('vip_minimum', 0) or 0),
        ),
        rooms=tuple(rooms),
    )


def parse_time(value, where: str) -> time:
    try:
        return datetime.strptime(str(value).strip(), '%H:%M').time()
    except (ValueError, AttributeError):
        raise ValueError(f'{where}：「{value}」格式應為 HH:MM') from None
