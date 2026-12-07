"""Комментарии к сменам и дням, @упоминания сотрудников."""
from datetime import date
import time

import db
from core import NotFoundError, PermissionDeniedError, ValidationDomainError
from core.permissions import can_post_comment, require_permission, Permission

MAX_COMMENT_LEN = 500


async def create_comment(
    actor,
    branch_id: int,
    target_date: str,
    body: str,
    shift_id: int | None = None,
    mentioned_user_ids: list[int] | None = None,
    now_ts: int | None = None,
) -> dict:
    clean_body = (body or "").strip()
    if not clean_body or len(clean_body) > MAX_COMMENT_LEN:
        raise ValidationDomainError(f"Комментарий должен быть от 1 до {MAX_COMMENT_LEN} символов.")
    try:
        date.fromisoformat(target_date)
    except ValueError as exc:
        raise ValidationDomainError("Некорректная дата комментария.") from exc

    branch = await db.get_branch(branch_id)
    if not branch or not branch["is_active"]:
        raise NotFoundError("Филиал не найден.")

    unique_mentions = sorted(set(int(uid) for uid in (mentioned_user_ids or [])))
    shift_owner_id = None

    async with db.open_db() as conn:
        if shift_id is not None:
            async with conn.execute(
                "SELECT id, user_id, date_str FROM schedules WHERE id = ?",
                (shift_id,),
            ) as cur:
                srow = await cur.fetchone()
            if not srow:
                raise NotFoundError("Смена для комментария не найдена.")
            shift_owner_id = srow["user_id"]
            if srow["date_str"] != target_date:
                raise ValidationDomainError("Дата комментария не совпадает с датой смены.")

        if not can_post_comment(
            actor,
            branch_id=branch_id,
            shift_owner_id=shift_owner_id,
            is_day_comment=(shift_id is None),
            has_mentions=bool(unique_mentions),
        ):
            raise PermissionDeniedError("Недостаточно прав для публикации комментария или @упоминаний.")

        if unique_mentions:
            placeholders = ",".join("?" for _ in unique_mentions)
            async with conn.execute(
                f"SELECT telegram_id FROM users WHERE telegram_id IN ({placeholders}) AND status = ?",
                (*unique_mentions, db.USER_ACTIVE),
            ) as ucur:
                found = {r[0] for r in await ucur.fetchall()}
            if len(found) != len(unique_mentions):
                raise ValidationDomainError("Один или несколько упомянутых сотрудников не найдены или неактивны.")

        now = int(time.time()) if now_ts is None else int(now_ts)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = await conn.execute(
                "INSERT INTO comments (branch_id, author_id, target_date, shift_id, body, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (branch_id, actor["telegram_id"], target_date, shift_id, clean_body, now),
            )
            cid = cursor.lastrowid
            for uid in unique_mentions:
                await conn.execute(
                    "INSERT INTO comment_mentions (comment_id, mentioned_user_id) VALUES (?, ?)",
                    (cid, uid),
                )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    return {
        "id": cid,
        "branch_id": branch_id,
        "author_id": actor["telegram_id"],
        "author_name": actor["full_name"],
        "author_role": actor["role"],
        "target_date": target_date,
        "shift_id": shift_id,
        "body": clean_body,
        "mentioned_user_ids": unique_mentions,
        "created_at": now,
    }


async def list_comments(
    actor,
    branch_id: int,
    date_from: str,
    date_to: str,
    limit: int = 100,
    offset: int = 0,
) -> list[dict]:
    require_permission(actor, Permission.VIEW_OWN_SCHEDULE, target_branch_id=branch_id)
    async with db.open_db() as conn:
        async with conn.execute(
            """
            SELECT c.*, u.full_name AS author_name, u.role AS author_role
            FROM comments c
            JOIN users u ON u.telegram_id = c.author_id
            WHERE c.branch_id = ? AND c.target_date >= ? AND c.target_date <= ?
            ORDER BY c.target_date DESC, c.created_at DESC
            LIMIT ? OFFSET ?
            """,
            (branch_id, date_from, date_to, limit, offset),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]

        if not rows:
            return []
        cids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in cids)
        async with conn.execute(
            f"""
            SELECT cm.comment_id, cm.mentioned_user_id, u.full_name
            FROM comment_mentions cm
            JOIN users u ON u.telegram_id = cm.mentioned_user_id
            WHERE cm.comment_id IN ({placeholders})
            ORDER BY cm.mentioned_user_id
            """,
            cids,
        ) as mcur:
            mentions_map: dict[int, list[dict]] = {}
            for m in await mcur.fetchall():
                mentions_map.setdefault(m["comment_id"], []).append(
                    {"user_id": m["mentioned_user_id"], "full_name": m["full_name"]}
                )

    for r in rows:
        r["mentions"] = mentions_map.get(r["id"], [])
    return rows
