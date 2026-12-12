"""
訂位核心邏輯：排包廂、擋重疊、算訂金、推薦替代方案、到店提醒

分層：
    venue.py          場館設定（包廂、營業時段、時間刻度、訂金規則）
    booking_store.py  資料層（交易與唯一約束，重複訂位在這裡被擋掉）
    booking.py        這一層：決定「排哪一間、能不能排、沒位子要推什麼」
    booking_chat.py   對話層（解析訊息、多輪追問、產生 LINE 回覆）
"""

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from support_bot import booking_store as store
from support_bot.venue import MINUTE_FORMAT

# 確認碼用的字元：去掉 0/O/1/I，避免客人或店員唸錯、抄錯
CODE_ALPHABET = 'ACDEFGHJKLMNPQRSTUVWXYZ23456789'
CODE_LENGTH = 6
CODE_ATTEMPTS = 5

# 推薦替代時段時，往前後各找幾個小時
ALTERNATIVE_HOURS = 1

TOO_EARLY = 'too_early'
TOO_LARGE = 'too_large'
NOT_ALIGNED = 'not_aligned'
FULL = 'full'


@dataclass(frozen=True)
class Alternative:
    room: object
    starts_at: object


@dataclass(frozen=True)
class Rejected:
    """無法成立的訂位；reason 為上面的常數，alternatives 是可以改訂的選項"""
    reason: str
    alternatives: tuple = ()


@dataclass(frozen=True)
class Booked:
    booking: dict
    room: object

    @property
    def code(self) -> str:
        return self.booking['code']

    @property
    def deposit(self) -> int:
        return self.booking['deposit']


class BookingService:
    def __init__(self, venue, on_conflict=None):
        self.venue = venue
        # on_conflict：測試用的鉤子，在「查到有空位」與「真的寫入」之間插入別人的訂位，
        # 用來重現兩個人同時搶同一時段的情況
        self.on_conflict = on_conflict

    # ── 查詢 ────────────────────────────────────────────────

    def free_rooms(self, starts_at, party_size: int) -> tuple:
        """這個時間、這組人數可以用哪些包廂（小的優先）"""
        candidates = self.venue.rooms_fitting(party_size)
        if not candidates or not self.venue.fits(starts_at):
            return ()
        slots = self.venue.slots(starts_at)
        taken = store.taken_slots([room.id for room in candidates], slots)
        taken_rooms = {room_id for room_id, _ in taken}
        return tuple(room for room in candidates if room.id not in taken_rooms)

    def alternatives(self, starts_at, party_size: int, wanted_room=None) -> tuple:
        """
        沒位子時的替代方案，依序：
        1. 同時段的其他包廂（指定包廂被訂走時最有用）
        2. 同一間包廂的前後 ALTERNATIVE_HOURS 小時
        """
        results = []
        for room in self.free_rooms(starts_at, party_size):
            if wanted_room is None or room.id != wanted_room.id:
                results.append(Alternative(room, starts_at))

        step = timedelta(minutes=self.venue.slot_minutes)
        offsets = range(1, int(ALTERNATIVE_HOURS * 60 / self.venue.slot_minutes) + 1)
        for offset in offsets:
            for moment in (starts_at - step * offset, starts_at + step * offset):
                for room in self.free_rooms(moment, party_size):
                    if wanted_room is None or room.id == wanted_room.id:
                        results.append(Alternative(room, moment))
        return tuple(results)

    def deposit_for(self, party_size: int, room) -> int:
        return self.venue.deposit.amount(party_size, room)

    # ── 建立訂位 ────────────────────────────────────────────

    def book(self, line_user_id, display_name, starts_at, party_size, now, wanted_room=None):
        """
        建立訂位；成功回傳 Booked，失敗回傳 Rejected（附替代方案）
        starts_at 為場館當地時間（不帶時區），需對齊時間刻度
        """
        if not self.venue.aligned(starts_at):
            return Rejected(NOT_ALIGNED)
        if not self.venue.rooms_fitting(party_size):
            return Rejected(TOO_LARGE)
        if not self.venue.fits(starts_at):
            return Rejected(TOO_EARLY)

        free = self.free_rooms(starts_at, party_size)
        if wanted_room is not None:
            free = tuple(room for room in free if room.id == wanted_room.id)
        if not free:
            return Rejected(FULL, self.alternatives(starts_at, party_size, wanted_room))

        room = free[0]
        ends_at = starts_at + timedelta(minutes=self.venue.default_duration_minutes)
        deposit = self.deposit_for(party_size, room)
        status = store.DEPOSIT_PENDING if deposit else store.CONFIRMED

        if self.on_conflict:
            self.on_conflict(starts_at, party_size, room)

        for _ in range(CODE_ATTEMPTS):
            try:
                booking = store.insert_booking(
                    code=new_code(),
                    room_id=room.id,
                    line_user_id=line_user_id,
                    display_name=display_name,
                    party_size=party_size,
                    business_day=self.venue.business_day(starts_at),
                    starts_at=starts_at,
                    ends_at=ends_at,
                    status=status,
                    deposit=deposit,
                    slots=self.venue.slots(starts_at),
                    created_at=now,
                )
            except store.CodeTaken:
                continue  # 確認碼撞號，換一個再試
            except store.SlotTaken:
                # 查到空位之後才被別人搶走（資料庫的唯一約束擋下來的那一筆）
                return Rejected(FULL, self.alternatives(starts_at, party_size, wanted_room))
            return Booked(booking, room)
        raise RuntimeError('連續產生重複的確認碼，請檢查確認碼長度設定')

    # ── 店長操作 ────────────────────────────────────────────

    def bookings_tonight(self, now) -> list:
        return store.bookings_on(self.venue.business_day(now))

    def cancel(self, code: str) -> bool:
        return store.cancel_booking(code)

    def mark_arrived(self, code: str) -> bool:
        return store.set_status(code, store.ARRIVED, allowed=(store.CONFIRMED, store.DEPOSIT_PENDING))

    def mark_no_show(self, code: str) -> bool:
        return store.set_status(code, store.NO_SHOW, allowed=(store.CONFIRMED, store.DEPOSIT_PENDING))

    # ── 到店提醒 ────────────────────────────────────────────

    def due_reminders(self, now, lead_minutes: int = 120) -> list:
        """
        該提醒的訂位：同一營業日、開始時間在 lead_minutes 之內、還沒提醒過
        回傳後呼叫 mark_reminded()，同一筆不會提醒兩次
        """
        return store.pending_reminders(
            self.venue.business_day(now), now + timedelta(minutes=lead_minutes)
        )

    def mark_reminded(self, booking: dict, now) -> None:
        store.mark_reminded(booking['id'], now)


def new_code() -> str:
    return ''.join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def parse_minute(text: str) -> datetime:
    """把資料庫裡的「YYYY-MM-DD HH:MM」轉回 datetime"""
    return datetime.strptime(text, MINUTE_FORMAT)
