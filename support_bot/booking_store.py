"""
訂位資料層（沿用 database.get_db_cursor()，同一份 SQL 在 SQLite 與 PostgreSQL 都能跑）

重點在 insert_booking()：訂位與它佔用的時間格寫在同一個交易裡，
booking_slots 的 (room_id, slot) 主鍵負責擋掉重複訂位。
應用層「先查有沒有空位、再寫入」在兩個人同時送出時會雙雙通過檢查，
真正的保證必須放在資料庫，不是放在檢查的那段程式。
"""

import json
import sqlite3

import psycopg2

from support_bot import database as db
from support_bot.venue import DAY_FORMAT, MINUTE_FORMAT

# 兩種資料庫違反唯一約束時丟的例外類型不同，一起接
INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg2.IntegrityError)

CONFIRMED = 'confirmed'
DEPOSIT_PENDING = 'deposit_pending'
ARRIVED = 'arrived'
NO_SHOW = 'no_show'
CANCELLED = 'cancelled'

# 仍然佔著包廂的狀態（取消後時間格會被刪掉，所以不含 cancelled）
ACTIVE_STATUSES = (CONFIRMED, DEPOSIT_PENDING, ARRIVED, NO_SHOW)


class SlotTaken(Exception):
    """這間包廂的某一格已經被別人訂走"""


class CodeTaken(Exception):
    """確認碼撞號，呼叫端換一個再試"""


def insert_booking(code, room_id, line_user_id, display_name, party_size,
                   business_day, starts_at, ends_at, status, deposit, slots, created_at) -> dict:
    """
    新增一筆訂位，並登記它佔用的時間格；時間參數為 datetime，寫入時轉成字串
    時段已被訂走時丟 SlotTaken，確認碼撞號時丟 CodeTaken
    """
    try:
        with db.get_db_cursor() as cursor:
            cursor.execute('''
                INSERT INTO bookings (
                    code, room_id, line_user_id, display_name, party_size,
                    business_day, starts_at, ends_at, status, deposit, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
            ''', (
                code, room_id, line_user_id, display_name, party_size,
                business_day.strftime(DAY_FORMAT), starts_at.strftime(MINUTE_FORMAT),
                ends_at.strftime(MINUTE_FORMAT), status, deposit, created_at.strftime(MINUTE_FORMAT),
            ))
            booking = cursor.fetchone()
            for slot in slots:
                cursor.execute(
                    'INSERT INTO booking_slots (room_id, slot, booking_id) VALUES (%s, %s, %s)',
                    (room_id, slot.strftime(MINUTE_FORMAT), booking['id']),
                )
            return booking
    except INTEGRITY_ERRORS:
        # 交易已經整筆回滾。確認碼若已存在，代表撞到別人已提交的訂位，否則就是時段被搶走
        if find_booking(code):
            raise CodeTaken(code) from None
        raise SlotTaken(room_id) from None


def taken_slots(room_ids, slots) -> set:
    """這些包廂在這些時間格中已被佔用的 (包廂, 時間格)；用於訂位前的預先檢查與推薦替代方案"""
    room_ids, slot_texts = list(room_ids), [slot.strftime(MINUTE_FORMAT) for slot in slots]
    if not room_ids or not slot_texts:
        return set()
    placeholders = ', '.join(['%s'] * len(room_ids))
    slot_placeholders = ', '.join(['%s'] * len(slot_texts))
    with db.get_db_cursor() as cursor:
        cursor.execute(
            f'SELECT room_id, slot FROM booking_slots '
            f'WHERE room_id IN ({placeholders}) AND slot IN ({slot_placeholders})',
            tuple(room_ids) + tuple(slot_texts),
        )
        return {(row['room_id'], row['slot']) for row in cursor.fetchall()}


def find_booking(code: str) -> dict:
    with db.get_db_cursor() as cursor:
        cursor.execute('SELECT * FROM bookings WHERE code = %s', (code.upper(),))
        return cursor.fetchone()


def bookings_on(business_day, statuses=ACTIVE_STATUSES) -> list:
    """某個營業日的訂位（依開始時間排序）"""
    placeholders = ', '.join(['%s'] * len(statuses))
    with db.get_db_cursor() as cursor:
        cursor.execute(
            f'SELECT * FROM bookings WHERE business_day = %s AND status IN ({placeholders}) '
            f'ORDER BY starts_at, room_id',
            (business_day.strftime(DAY_FORMAT),) + tuple(statuses),
        )
        return cursor.fetchall()


def set_status(code: str, status: str, allowed=ACTIVE_STATUSES) -> bool:
    """
    改變訂位狀態；只有目前狀態在 allowed 內才會改
    回傳: 是否真的改到
    """
    placeholders = ', '.join(['%s'] * len(allowed))
    with db.get_db_cursor() as cursor:
        cursor.execute(
            f'UPDATE bookings SET status = %s WHERE code = %s AND status IN ({placeholders})',
            (status, code.upper()) + tuple(allowed),
        )
        return cursor.rowcount == 1


def cancel_booking(code: str) -> bool:
    """
    取消訂位並釋放時間格，讓同一時段可以重新接受訂位
    回傳: 是否真的取消（已取消或查不到時為 False）
    """
    placeholders = ', '.join(['%s'] * len(ACTIVE_STATUSES))
    with db.get_db_cursor() as cursor:
        cursor.execute(
            f'UPDATE bookings SET status = %s WHERE code = %s AND status IN ({placeholders})',
            (CANCELLED, code.upper()) + tuple(ACTIVE_STATUSES),
        )
        if cursor.rowcount != 1:
            return False
        cursor.execute(
            'DELETE FROM booking_slots WHERE booking_id = '
            '(SELECT id FROM bookings WHERE code = %s)',
            (code.upper(),),
        )
        return True


def pending_reminders(business_day, until) -> list:
    """還沒提醒、且開始時間已經在 until 之前的訂位（到店提醒用）"""
    with db.get_db_cursor() as cursor:
        cursor.execute('''
            SELECT * FROM bookings
            WHERE business_day = %s AND reminded_at IS NULL
              AND starts_at <= %s AND status IN (%s, %s)
            ORDER BY starts_at, room_id
        ''', (
            business_day.strftime(DAY_FORMAT), until.strftime(MINUTE_FORMAT),
            CONFIRMED, DEPOSIT_PENDING,
        ))
        return cursor.fetchall()


def mark_reminded(booking_id: int, now) -> None:
    with db.get_db_cursor() as cursor:
        cursor.execute(
            'UPDATE bookings SET reminded_at = %s WHERE id = %s',
            (now.strftime(MINUTE_FORMAT), booking_id),
        )


def load_draft(line_user_id: str) -> dict:
    """
    取出這位客人尚未完成的訂位對話狀態；沒有時回傳空字典
    回傳的字典含 updated_at，呼叫端用它判斷草稿是否過期
    """
    with db.get_db_cursor() as cursor:
        cursor.execute(
            'SELECT draft, updated_at FROM booking_drafts WHERE line_user_id = %s', (line_user_id,)
        )
        row = cursor.fetchone()
    if not row:
        return {}
    return {**json.loads(row['draft']), 'updated_at': row['updated_at']}


def save_draft(line_user_id: str, draft: dict, now) -> None:
    with db.get_db_cursor() as cursor:
        cursor.execute('''
            INSERT INTO booking_drafts (line_user_id, draft, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (line_user_id)
            DO UPDATE SET draft = %s, updated_at = %s
        ''', (
            line_user_id, json.dumps(draft, ensure_ascii=False), now.strftime(MINUTE_FORMAT),
            json.dumps(draft, ensure_ascii=False), now.strftime(MINUTE_FORMAT),
        ))


def clear_draft(line_user_id: str) -> None:
    with db.get_db_cursor() as cursor:
        cursor.execute('DELETE FROM booking_drafts WHERE line_user_id = %s', (line_user_id,))
