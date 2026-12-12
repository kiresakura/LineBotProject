"""
訂位對話層：把客人的訊息變成訂位，把店長的指令變成操作

一句話就能訂位（「週五晚上9點 6個人 想要包廂」），缺欄位就追問，
對話狀態存在 booking_drafts，所以客人可以分好幾句講完，中間插問別的也不會忘記。
這一層只產生 LINE 訊息物件，不呼叫 LINE API，Webhook 與本機示範共用同一份邏輯。
"""

import logging
from datetime import timedelta

from linebot.v3.messaging import TextMessage

from support_bot import booking as booking_logic
from support_bot import booking_store as store
from support_bot.booking_parser import Draft, has_booking_intent, wants_to_quit

logger = logging.getLogger(__name__)

WEEKDAY_NAMES = '一二三四五六日'

# 客人中斷去問別的事情後，訂位對話保留多久
DRAFT_TIMEOUT_MINUTES = 30

ADMIN_COMMANDS = ('/今日訂位', '/取消', '/到店', '/未到')

FIELD_PROMPTS = {
    'date': '請問是哪一天？（例如：今晚、週五、11/8）',
    'time': '請問幾點進場？我們 {open}–{close} 營業，以 {slot} 分鐘為單位（例如：晚上 9 點、21:30）',
    'party_size': '請問幾位？8 位以上或 VIP 包廂需要先付訂金。',
}

STATUS_LABELS = {
    store.CONFIRMED: '✅ 已確認',
    store.DEPOSIT_PENDING: '💰 待付訂金',
    store.ARRIVED: '🟢 已到店',
    store.NO_SHOW: '⚠️ 未到',
    store.CANCELLED: '✖️ 已取消',
}


def weekday_of(moment) -> str:
    return WEEKDAY_NAMES[moment.weekday()]


def format_day(moment) -> str:
    return f'{moment:%m/%d}（{weekday_of(moment)}）'


def format_span(starts_at, ends_at) -> str:
    return f'{format_day(starts_at)} {starts_at:%H:%M}–{ends_at:%H:%M}'


def money(amount: int) -> str:
    return f'{amount:,} 元'


class BookingChat:
    def __init__(self, venue, parser, service=None, notifier=None):
        self.venue = venue
        self.parser = parser
        self.service = service or booking_logic.BookingService(venue)
        self.notifier = notifier

    # ── 客人的訂位對話 ──────────────────────────────────────

    def handle(self, user_id: str, display_name: str, text: str, now):
        """
        處理客人的一則訊息
        回傳 LINE 訊息物件；這則訊息與訂位無關時回傳 None，交回原本的 FAQ／轉真人流程
        now 為場館當地時間（不帶時區）
        """
        saved = self.load_active_draft(user_id, now)
        if saved is None and not has_booking_intent(text):
            return None

        if saved is not None and wants_to_quit(text):
            store.clear_draft(user_id)
            return TextMessage(text='好的，這次訂位先取消了。隨時再跟我說「訂包廂」都可以 🙏')

        parsed = self.parser.parse(text, now)
        draft = saved.merge(parsed) if saved is not None else parsed

        # 進行中的對話收到一則完全沒有訂位資訊的訊息：讓它走原本的 FAQ 流程，草稿留著
        if saved is not None and draft == saved and not has_booking_intent(text):
            return None

        missing = draft.missing()
        if missing:
            store.save_draft(user_id, draft.to_dict(), now)
            return TextMessage(text=self.ask_for(missing[0], draft))
        return self.try_book(user_id, display_name, draft, now)

    def load_active_draft(self, user_id: str, now):
        """取出還有效的訂位草稿；逾時的草稿直接丟掉，回傳 None"""
        saved = store.load_draft(user_id)
        if not saved:
            return None
        updated_at = saved.get('updated_at')
        if updated_at:
            age = now - booking_logic.parse_minute(updated_at)
            if age > timedelta(minutes=DRAFT_TIMEOUT_MINUTES):
                store.clear_draft(user_id)
                return None
        return Draft.from_dict(saved)

    def ask_for(self, field: str, draft: Draft) -> str:
        """追問缺少的欄位，並把已經知道的資訊回報給客人，確認有聽懂"""
        prompt = FIELD_PROMPTS[field].format(
            open=f'{self.venue.open_time:%H:%M}',
            close=f'{self.venue.close_time:%H:%M}',
            slot=self.venue.slot_minutes,
        )
        known = self.describe_known(draft)
        return f'{known}\n{prompt}' if known else prompt

    def describe_known(self, draft: Draft) -> str:
        parts = []
        if draft.date:
            parts.append(booking_logic.parse_minute(f'{draft.date} 00:00').strftime('%m/%d'))
        if draft.time:
            parts.append(draft.time)
        if draft.party_size:
            parts.append(f'{draft.party_size} 位')
        room = self.venue.room(draft.room_id) if draft.room_id else None
        if room:
            parts.append(room.name)
        return f'收到：{"、".join(parts)}' if parts else ''

    def try_book(self, user_id: str, display_name: str, draft: Draft, now):
        """欄位齊了，實際去訂；訂不到時回覆原因與替代方案"""
        starts_at = draft.starts_at()
        wanted_room = self.venue.room(draft.room_id) if draft.room_id else None
        result = self.service.book(
            user_id, display_name, starts_at, draft.party_size, now, wanted_room=wanted_room
        )

        if isinstance(result, booking_logic.Booked):
            store.clear_draft(user_id)
            return TextMessage(text=self.confirmation(result))

        # 訂不到：草稿留著，客人回「21:30」或「星港廳」就能直接改訂
        store.save_draft(user_id, draft.to_dict(), now)
        return TextMessage(text=self.rejection(result, draft, starts_at))

    def confirmation(self, booked) -> str:
        booking = booked.booking
        starts_at = booking_logic.parse_minute(booking['starts_at'])
        ends_at = booking_logic.parse_minute(booking['ends_at'])
        lines = [
            '📝 已為您保留（待付訂金）' if booked.deposit else '✅ 訂位完成',
            f'{self.venue.name}｜{booked.room.name}',
            format_span(starts_at, ends_at),
            f'{booking["party_size"]} 位',
        ]
        if booked.deposit:
            lines.append(f'訂金：{money(booked.deposit)}')
        lines.append(f'確認碼：{booked.code}')
        lines.append('')
        if booked.deposit:
            lines.append(
                f'{self.venue.deposit.party_size_from} 位以上或 VIP 包廂需先付訂金，'
                '收到款項後才算確認完成，專人會再與您聯繫付款方式。'
            )
        else:
            lines.append('到店請出示確認碼；要改時間或取消，直接留言告訴我就好。')
        return '\n'.join(lines)

    def rejection(self, rejected, draft: Draft, starts_at) -> str:
        if rejected.reason == booking_logic.NOT_ALIGNED:
            return (f'我們以 {self.venue.slot_minutes} 分鐘為單位安排換場，'
                    f'請改成整點或半點（例如 {starts_at:%H}:00 或 {starts_at:%H}:30）。')

        if rejected.reason == booking_logic.TOO_LARGE:
            largest = max(self.venue.rooms, key=lambda room: room.capacity)
            return (f'最大的包廂是{largest.name}，可容納 {largest.capacity} 位。'
                    f'{draft.party_size} 位需要併廂，我請專人跟您確認安排 🙏')

        if rejected.reason == booking_logic.TOO_EARLY:
            latest = self.venue.session_end(self.venue.business_day(starts_at)) - timedelta(
                minutes=self.venue.default_duration_minutes
            )
            return (f'我們的營業時間是 {self.venue.open_time:%H:%M}–{self.venue.close_time:%H:%M}（跨午夜），'
                    f'一筆訂位 {self.venue.default_duration_minutes // 60} 小時，'
                    f'當天最晚 {latest:%H:%M} 進場。請換一個時間 🙏')

        lines = [f'😣 {format_day(starts_at)} {starts_at:%H:%M} '
                 f'{draft.party_size} 位的包廂剛好都滿了。']
        if rejected.alternatives:
            lines.append('這幾個時段還有位子：')
            for alternative in rejected.alternatives[:4]:
                lines.append(f'・{alternative.room.name} {alternative.starts_at:%H:%M}'
                             f'（{alternative.room.capacity} 人）')
            lines.append('')
            lines.append('回覆想要的時間或包廂名稱就可以改訂，例如「21:30」。')
        else:
            lines.append('前後一小時也都排滿了，我請專人幫您看看其他日期 🙏')
        return '\n'.join(lines)

    # ── 店長指令 ────────────────────────────────────────────

    def admin_command(self, command: str, args: str, now):
        if command == '/今日訂位':
            return TextMessage(text=self.tonight_summary(now))

        code = args.strip().upper()
        if not code:
            return TextMessage(text=f'❌ 請輸入確認碼，例如：{command} K7M2PQ')

        booking = store.find_booking(code)
        if not booking:
            return TextMessage(text=f'❌ 找不到確認碼 {code}')

        actions = {
            '/取消': (self.service.cancel, '已取消'),
            '/到店': (self.service.mark_arrived, '已標記到店'),
            '/未到': (self.service.mark_no_show, '已標記未到'),
        }
        action, done = actions[command]
        if not action(code):
            return TextMessage(text=f'❌ {code} 目前是「{STATUS_LABELS[booking["status"]]}」，無法執行 {command}')

        room = self.venue.room(booking['room_id'])
        starts_at = booking_logic.parse_minute(booking['starts_at'])
        note = ''
        if command == '/未到' and booking['deposit']:
            note = f'\n訂金 {money(booking["deposit"])} 依規定沒收，日結會列入。'
        elif command == '/取消':
            note = '\n該時段已釋放，可以重新接受訂位。'
        return TextMessage(text=(
            f'✅ {code} {done}\n'
            f'{room.name if room else booking["room_id"]} '
            f'{starts_at:%H:%M} {booking["party_size"]} 位 {booking["display_name"]}{note}'
        ))

    def tonight_summary(self, now) -> str:
        day = self.venue.business_day(now)
        bookings = self.service.bookings_tonight(now)
        if not bookings:
            return f'📋 {format_day(day)} 今晚還沒有訂位'

        lines = [f'📋 {format_day(day)} 今晚訂位 {len(bookings)} 筆']
        for booking in bookings:
            room = self.venue.room(booking['room_id'])
            starts_at = booking_logic.parse_minute(booking['starts_at'])
            deposit = f' 訂金{money(booking["deposit"])}' if booking['deposit'] else ''
            lines.append(
                f'{starts_at:%H:%M} {room.name if room else booking["room_id"]} '
                f'{booking["party_size"]}位 {booking["display_name"]} '
                f'{STATUS_LABELS[booking["status"]]}{deposit} {booking["code"]}'
            )
        arrived = sum(1 for booking in bookings if booking['status'] == store.ARRIVED)
        pending = sum(1 for booking in bookings if booking['status'] == store.DEPOSIT_PENDING)
        lines.append(f'（已到店 {arrived}、待付訂金 {pending}）')
        return '\n'.join(lines)

    # ── 到店提醒 ────────────────────────────────────────────

    def send_reminders(self, now, lead_minutes: int = 120) -> list:
        """
        把今晚即將到場、還沒提醒過的訂位提醒客人
        走既有的通知介面：HANDOFF_NOTIFIER=log 時寫 log，line_push 時用 Messaging API 推播
        回傳: 已送出提醒的訂位
        """
        if self.notifier is None:
            return []
        sent = []
        for booking in self.service.due_reminders(now, lead_minutes):
            try:
                self.notifier.push_to(booking['line_user_id'], self.reminder_text(booking))
            except Exception:
                # 推播失敗不標記為已提醒，下一次心跳會再試
                logger.exception('到店提醒推播失敗 %s', booking['code'])
                continue
            self.service.mark_reminded(booking, now)
            sent.append(booking)
        return sent

    def reminder_text(self, booking: dict) -> str:
        room = self.venue.room(booking['room_id'])
        starts_at = booking_logic.parse_minute(booking['starts_at'])
        lines = [
            '🔔 今晚見！',
            f'{self.venue.name}｜{room.name if room else booking["room_id"]} '
            f'{starts_at:%H:%M}（{booking["party_size"]} 位）',
            f'確認碼 {booking["code"]}',
        ]
        if booking['status'] == store.DEPOSIT_PENDING:
            lines.append(f'訂金 {money(booking["deposit"])} 還沒收到，請在進場前完成付款。')
        else:
            lines.append('要改時間或取消，直接回覆這則訊息就好。')
        return '\n'.join(lines)
