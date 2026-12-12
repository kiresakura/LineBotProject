"""訂位核心邏輯：排包廂、擋重疊（含清潔緩衝）、人數容量、訂金、替代方案、重複訂位"""

import threading
from datetime import datetime, timedelta

import pytest

from support_bot import booking as booking_logic
from support_bot import booking_store as store
from support_bot.booking import BookingService

# 2026-11-06 是星期五；營業時段 19:00 至隔日 03:00
FRIDAY_21 = datetime(2026, 11, 6, 21, 0)
NOW = datetime(2026, 11, 6, 19, 30)


@pytest.fixture
def service(db, venue):
    return BookingService(venue)


def book(service, starts_at=FRIDAY_21, party_size=4, user='U1', name='王小姐', room=None):
    return service.book(user, name, starts_at, party_size, NOW, wanted_room=room)


# ── 基本訂位 ────────────────────────────────────────────────

def test_book_assigns_the_smallest_room_that_fits(service, venue):
    result = book(service, party_size=4)

    assert isinstance(result, booking_logic.Booked)
    assert result.room.id == 'A'          # 星港廳 6 人，是容得下 4 位最小的一間
    assert result.booking['status'] == store.CONFIRMED
    assert result.booking['business_day'] == '2026-11-06'
    assert result.booking['ends_at'] == '2026-11-06 23:00'
    assert len(result.code) == booking_logic.CODE_LENGTH


def test_book_skips_rooms_that_are_too_small(service):
    result = book(service, party_size=10)

    assert result.room.id == 'C'          # 潮間廳 12 人；A（6）B（8）容不下
    assert result.booking['party_size'] == 10


def test_after_midnight_booking_belongs_to_the_previous_business_day(service):
    result = book(service, starts_at=datetime(2026, 11, 7, 1, 0))

    assert result.booking['business_day'] == '2026-11-06'
    assert result.booking['starts_at'] == '2026-11-07 01:00'


def test_party_larger_than_every_room_is_rejected(service):
    result = book(service, party_size=30)

    assert result == booking_logic.Rejected(booking_logic.TOO_LARGE)


def test_time_outside_business_hours_is_rejected(service):
    result = book(service, starts_at=datetime(2026, 11, 6, 15, 0))

    assert result.reason == booking_logic.TOO_EARLY


def test_booking_that_would_run_past_closing_is_rejected(service):
    # 02:00 進場 + 2 小時 = 04:00，已經打烊
    result = book(service, starts_at=datetime(2026, 11, 7, 2, 0))

    assert result.reason == booking_logic.TOO_EARLY


def test_time_not_on_the_slot_grid_is_rejected(service):
    result = book(service, starts_at=datetime(2026, 11, 6, 21, 10))

    assert result.reason == booking_logic.NOT_ALIGNED


# ── 時段重疊與清潔緩衝 ──────────────────────────────────────

def test_same_room_cannot_be_booked_for_an_overlapping_time(service):
    first = book(service, party_size=6)                                  # A 21:00–23:00
    room = first.room

    second = book(service, starts_at=datetime(2026, 11, 6, 22, 0), party_size=6, user='U2', room=room)

    assert second.reason == booking_logic.FULL


def test_cleaning_buffer_blocks_the_slot_right_after_a_booking(service, venue):
    first = book(service, party_size=6)                                  # A 21:00–23:00
    room = first.room

    # 23:00 緊接著上一組結束，被 30 分鐘清潔緩衝擋下
    blocked = book(service, starts_at=datetime(2026, 11, 6, 23, 0), party_size=6, user='U2', room=room)
    assert blocked.reason == booking_logic.FULL

    # 23:30 起才排得進來
    allowed = book(service, starts_at=datetime(2026, 11, 6, 23, 30), party_size=6, user='U3', room=room)
    assert isinstance(allowed, booking_logic.Booked)
    assert allowed.room.id == room.id


def test_other_rooms_at_the_same_time_are_still_available(service):
    first = book(service, party_size=6)

    second = book(service, party_size=6, user='U2')

    assert isinstance(second, booking_logic.Booked)
    assert second.room.id != first.room.id


def test_cancelling_releases_the_slot(service):
    first = book(service, party_size=6)
    room = first.room
    assert book(service, party_size=6, user='U2', room=room).reason == booking_logic.FULL

    assert service.cancel(first.code) is True

    again = book(service, party_size=6, user='U3', room=room)
    assert isinstance(again, booking_logic.Booked)


# ── 訂金 ────────────────────────────────────────────────────

def test_small_party_in_a_normal_room_needs_no_deposit(service):
    result = book(service, party_size=6)

    assert result.deposit == 0
    assert result.booking['status'] == store.CONFIRMED


def test_large_party_needs_a_deposit_and_waits_for_payment(service):
    result = book(service, party_size=8)

    assert result.deposit == 8 * 300
    assert result.booking['status'] == store.DEPOSIT_PENDING


def test_vip_room_needs_a_deposit_even_for_a_small_party(service, venue):
    vip = next(room for room in venue.rooms if room.vip)

    result = book(service, party_size=4, room=vip)

    assert result.deposit == 2000          # 每人 300 × 4 = 1200，不到 VIP 最低訂金
    assert result.booking['status'] == store.DEPOSIT_PENDING


def test_large_vip_party_pays_the_per_person_amount(service, venue):
    vip = next(room for room in venue.rooms if room.vip)

    result = book(service, party_size=12, room=vip)

    assert result.deposit == 12 * 300      # 3600 > VIP 最低 2000


# ── 替代方案 ────────────────────────────────────────────────

def test_full_slot_suggests_other_rooms_at_the_same_time(service, venue):
    vip = next(room for room in venue.rooms if room.vip)
    book(service, party_size=4, room=vip)

    result = book(service, party_size=4, user='U2', room=vip)

    assert result.reason == booking_logic.FULL
    same_time = [a for a in result.alternatives if a.starts_at == FRIDAY_21]
    assert same_time and all(a.room.id != vip.id for a in same_time)


def test_full_slot_suggests_the_same_room_after_the_cleaning_buffer(service, venue):
    """指定的包廂被前一組的清潔緩衝卡住時，推薦緩衝結束後的時間"""
    vip = next(room for room in venue.rooms if room.vip)
    book(service, starts_at=datetime(2026, 11, 6, 19, 0), party_size=4, room=vip)

    result = book(service, party_size=4, user='U2', room=vip)   # 21:00 落在清潔緩衝那一格

    assert result.reason == booking_logic.FULL
    same_room = [a.starts_at for a in result.alternatives if a.room.id == vip.id]
    # 近的排前面：21:30 是清潔緩衝結束後最早能進場的時間
    assert same_room == [datetime(2026, 11, 6, 21, 30), datetime(2026, 11, 6, 22, 0)]


def test_alternatives_stay_within_one_hour_of_the_requested_time(service, venue):
    vip = next(room for room in venue.rooms if room.vip)
    book(service, starts_at=datetime(2026, 11, 6, 19, 0), party_size=4, room=vip)

    result = book(service, party_size=4, user='U2', room=vip)

    assert result.alternatives
    assert all(abs(a.starts_at - FRIDAY_21) <= timedelta(hours=booking_logic.ALTERNATIVE_HOURS)
               for a in result.alternatives)


def test_no_alternatives_when_every_room_is_taken_for_that_slot(service, venue):
    """
    每間包廂都在 21:00 被訂走時，前後一小時也沒得推：
    一筆訂位 2 小時，往前後各挪一小時都還是和原本的時段重疊。
    這時不硬湊方案，直接轉給專人處理。
    """
    for index, room in enumerate(venue.rooms):
        book(service, party_size=4, user=f'U{index}', room=room)

    result = book(service, party_size=4, user='U9')

    assert result.reason == booking_logic.FULL
    assert result.alternatives == ()


# ── 不重複訂位：資料庫層的保證 ──────────────────────────────

def test_slot_is_unique_per_room_in_the_database(db, venue):
    """同一間包廂的同一格只能有一筆：booking_slots 的主鍵直接擋掉"""
    service = BookingService(venue)
    first = book(service, party_size=6)
    slot = venue.slots(FRIDAY_21)[0]

    with pytest.raises(store.INTEGRITY_ERRORS):
        with db.get_db_cursor() as cursor:
            cursor.execute(
                'INSERT INTO booking_slots (room_id, slot, booking_id) VALUES (%s, %s, %s)',
                (first.room.id, slot.strftime('%Y-%m-%d %H:%M'), 999),
            )


def test_second_booker_loses_when_both_pass_the_availability_check(db, venue):
    """
    兩個人同時搶同一間同一時段：先查到有空位、再寫入，兩邊都會通過檢查。
    on_conflict 在「查完」與「寫入」之間插入對手的訂位，重現這個時序；
    真正擋下第二筆的是資料庫的唯一約束，不是應用層的檢查。
    """
    vip = next(room for room in venue.rooms if room.vip)
    rival = BookingService(venue)

    def rival_books_first(starts_at, party_size, room):
        rival.book('U2', '林先生', starts_at, party_size, NOW, wanted_room=room)

    service = BookingService(venue, on_conflict=rival_books_first)
    result = service.book('U1', '王小姐', FRIDAY_21, 4, NOW, wanted_room=vip)

    assert result.reason == booking_logic.FULL          # 自己這筆沒成立
    bookings = store.bookings_on(venue.business_day(FRIDAY_21))
    assert len(bookings) == 1                           # 只留下對手那一筆
    assert bookings[0]['line_user_id'] == 'U2'
    assert bookings[0]['room_id'] == vip.id


def test_failed_booking_leaves_no_half_written_rows(db, venue):
    """搶輸的那一筆不能留下訂位列或時間格：INSERT 在同一個交易裡，違反約束時整筆回滾"""
    vip = next(room for room in venue.rooms if room.vip)
    rival = BookingService(venue)
    service = BookingService(venue, on_conflict=lambda starts_at, party_size, room:
                             rival.book('U2', '林先生', starts_at, party_size, NOW, wanted_room=room))

    service.book('U1', '王小姐', FRIDAY_21, 4, NOW, wanted_room=vip)

    with db.get_db_cursor() as cursor:
        cursor.execute('SELECT COUNT(*) AS count FROM bookings')
        assert cursor.fetchone()['count'] == 1
        cursor.execute('SELECT COUNT(*) AS count FROM booking_slots')
        assert cursor.fetchone()['count'] == len(venue.slots(FRIDAY_21))
        cursor.execute('SELECT line_user_id FROM bookings')
        assert cursor.fetchone()['line_user_id'] == 'U2'


def test_only_one_of_many_concurrent_bookers_succeeds(db, venue):
    """真的開執行緒同時搶同一間 VIP：成功的只能有一筆，其餘拿到 FULL"""
    vip = next(room for room in venue.rooms if room.vip)
    start = threading.Barrier(5)
    results = []
    lock = threading.Lock()

    def grab(index):
        service = BookingService(venue)
        start.wait()
        outcome = service.book(f'U{index}', f'客人{index}', FRIDAY_21, 4, NOW, wanted_room=vip)
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=grab, args=(index,)) for index in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    booked = [r for r in results if isinstance(r, booking_logic.Booked)]
    assert len(results) == 5
    assert len(booked) == 1
    assert all(r.reason == booking_logic.FULL for r in results if not isinstance(r, booking_logic.Booked))
    assert len(store.bookings_on(venue.business_day(FRIDAY_21))) == 1


# ── 店長操作與提醒 ──────────────────────────────────────────

def test_mark_arrived_and_no_show(service):
    first = book(service, party_size=6)

    assert service.mark_arrived(first.code) is True
    assert store.find_booking(first.code)['status'] == store.ARRIVED
    # 已到店之後不能再標記未到
    assert service.mark_no_show(first.code) is False


def test_cancelled_booking_cannot_be_marked_arrived(service):
    first = book(service, party_size=6)
    service.cancel(first.code)

    assert service.mark_arrived(first.code) is False
    assert service.cancel(first.code) is False


def test_confirmation_code_lookup_is_case_insensitive(service):
    first = book(service, party_size=6)

    assert store.find_booking(first.code.lower())['code'] == first.code


def test_bookings_tonight_covers_the_whole_cross_midnight_session(service):
    book(service, starts_at=datetime(2026, 11, 6, 19, 0), party_size=4, user='U1')
    book(service, starts_at=datetime(2026, 11, 7, 1, 0), party_size=4, user='U2')
    book(service, starts_at=datetime(2026, 11, 7, 19, 0), party_size=4, user='U3')   # 隔天那一場

    tonight = service.bookings_tonight(datetime(2026, 11, 7, 0, 30))

    assert [b['line_user_id'] for b in tonight] == ['U1', 'U2']


def test_due_reminders_are_sent_once(service):
    first = book(service, starts_at=datetime(2026, 11, 6, 21, 0), party_size=4)

    due = service.due_reminders(datetime(2026, 11, 6, 19, 30), lead_minutes=120)
    assert [b['code'] for b in due] == [first.code]

    service.mark_reminded(due[0], datetime(2026, 11, 6, 19, 30))
    assert service.due_reminders(datetime(2026, 11, 6, 19, 30), lead_minutes=120) == []


def test_reminders_ignore_bookings_that_are_still_far_away(service):
    book(service, starts_at=datetime(2026, 11, 7, 1, 0), party_size=4)

    assert service.due_reminders(datetime(2026, 11, 6, 19, 30), lead_minutes=120) == []


def test_cancelled_bookings_are_not_reminded(service):
    first = book(service, starts_at=datetime(2026, 11, 6, 21, 0), party_size=4)
    service.cancel(first.code)

    assert service.due_reminders(datetime(2026, 11, 6, 19, 30), lead_minutes=120) == []
