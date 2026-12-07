"""RBAC матрица прав и политики доступа по ролям и филиалам."""
from enum import Enum

import db
from core import PermissionDeniedError


class Permission(str, Enum):
    VIEW_OWN_SCHEDULE = "view_own_schedule"
    REQUEST_SCHEDULE_CHANGE = "request_schedule_change"
    COMMENT_OWN_SHIFT = "comment_own_shift"
    CHECKIN_QR = "checkin_qr"
    MANAGE_OWN_SALES_PLAN = "manage_own_sales_plan"
    VIEW_OWN_PAY = "view_own_pay"
    VIEW_KNOWLEDGE = "view_knowledge"
    COMPLETE_CHECKLIST = "complete_checklist"
    VIEW_LIVE_STATUS_BRANCH = "view_live_status_branch"
    VIEW_LIVE_STATUS_ALL = "view_live_status_all"
    VIEW_BRANCH_LEADERBOARD = "view_branch_leaderboard"

    VIEW_BRANCH_SCHEDULE = "view_branch_schedule"
    APPROVE_SHIFT_REQUEST = "approve_shift_request"
    EDIT_BRANCH_SCHEDULE = "edit_branch_schedule"
    MANAGE_BRANCH_STAFF_STATUS = "manage_branch_staff_status"
    POST_DAY_COMMENT = "post_day_comment"
    MENTION_USERS = "mention_users"
    VIEW_TEAM_EFFICIENCY = "view_team_efficiency"
    MANAGE_MANAGER_TEAM = "manage_manager_team"
    UPDATE_SALES_ACTUAL = "update_sales_actual"

    SET_BRANCH_POINT = "set_branch_point"
    UNBIND_BRANCH_DEVICE = "unbind_branch_device"
    CREATE_BRANCH_INVITE = "create_branch_invite"
    EDIT_BRANCH_INFO = "edit_branch_info"
    VIEW_BRANCH_TIMESHEET = "view_branch_timesheet"
    ADJUST_BRANCH_TIMESHEET = "adjust_branch_timesheet"
    MANAGE_BRANCH_KNOWLEDGE = "manage_branch_knowledge"
    RECORD_BRANCH_REVENUE = "record_branch_revenue"

    VIEW_STAFFING_RATES = "view_staffing_rates"
    EDIT_STAFFING_RATES = "edit_staffing_rates"
    VIEW_ALL_TIMESHEETS = "view_all_timesheets"
    VERIFY_TIMESHEET = "verify_timesheet"

    VIEW_NETWORK_ANALYTICS = "view_network_analytics"
    VIEW_FOT_ANALYTICS = "view_fot_analytics"
    VIEW_REVENUE_EFFICIENCY = "view_revenue_efficiency"

    MANAGE_ALL_BRANCHES = "manage_all_branches"
    MANAGE_ROLES = "manage_roles"
    TRANSFER_USER_BRANCH = "transfer_user_branch"
    APPROVE_REGISTRATION = "approve_registration"
    BROADCAST = "broadcast"
    PAUSE_SYSTEM = "pause_system"
    CREATE_ADMIN_INVITE = "create_admin_invite"
    VIEW_AUDIT_EVENTS = "view_audit_events"


_WORKER_PERMS = frozenset({
    Permission.VIEW_OWN_SCHEDULE,
    Permission.REQUEST_SCHEDULE_CHANGE,
    Permission.COMMENT_OWN_SHIFT,
    Permission.CHECKIN_QR,
    Permission.MANAGE_OWN_SALES_PLAN,
    Permission.VIEW_OWN_PAY,
    Permission.VIEW_KNOWLEDGE,
    Permission.COMPLETE_CHECKLIST,
    Permission.VIEW_LIVE_STATUS_BRANCH,
    Permission.VIEW_BRANCH_LEADERBOARD,
})

_MANAGER_PERMS = _WORKER_PERMS | frozenset({
    Permission.VIEW_LIVE_STATUS_ALL,
    Permission.VIEW_BRANCH_SCHEDULE,
    Permission.APPROVE_SHIFT_REQUEST,
    Permission.EDIT_BRANCH_SCHEDULE,
    Permission.MANAGE_BRANCH_STAFF_STATUS,
    Permission.POST_DAY_COMMENT,
    Permission.MENTION_USERS,
    Permission.VIEW_TEAM_EFFICIENCY,
    Permission.MANAGE_MANAGER_TEAM,
    Permission.UPDATE_SALES_ACTUAL,
})

_BRANCH_ADMIN_PERMS = _MANAGER_PERMS | frozenset({
    Permission.SET_BRANCH_POINT,
    Permission.UNBIND_BRANCH_DEVICE,
    Permission.CREATE_BRANCH_INVITE,
    Permission.EDIT_BRANCH_INFO,
    Permission.VIEW_BRANCH_TIMESHEET,
    Permission.ADJUST_BRANCH_TIMESHEET,
    Permission.MANAGE_BRANCH_KNOWLEDGE,
    Permission.RECORD_BRANCH_REVENUE,
})

_HR_PERMS = frozenset({
    Permission.VIEW_OWN_SCHEDULE,
    Permission.VIEW_OWN_PAY,
    Permission.VIEW_KNOWLEDGE,
    Permission.COMPLETE_CHECKLIST,
    Permission.VIEW_BRANCH_SCHEDULE,
    Permission.VIEW_STAFFING_RATES,
    Permission.EDIT_STAFFING_RATES,
    Permission.VIEW_BRANCH_TIMESHEET,
    Permission.VIEW_ALL_TIMESHEETS,
    Permission.ADJUST_BRANCH_TIMESHEET,
    Permission.VERIFY_TIMESHEET,
    Permission.MANAGE_BRANCH_KNOWLEDGE,
})

_OPS_DIRECTOR_PERMS = frozenset({
    Permission.VIEW_OWN_SCHEDULE,
    Permission.VIEW_OWN_PAY,
    Permission.VIEW_KNOWLEDGE,
    Permission.COMPLETE_CHECKLIST,
    Permission.VIEW_LIVE_STATUS_BRANCH,
    Permission.VIEW_LIVE_STATUS_ALL,
    Permission.VIEW_BRANCH_SCHEDULE,
    Permission.VIEW_BRANCH_LEADERBOARD,
    Permission.VIEW_TEAM_EFFICIENCY,
    Permission.VIEW_BRANCH_TIMESHEET,
    Permission.VIEW_ALL_TIMESHEETS,
    Permission.VIEW_NETWORK_ANALYTICS,
    Permission.VIEW_FOT_ANALYTICS,
    Permission.VIEW_REVENUE_EFFICIENCY,
    Permission.RECORD_BRANCH_REVENUE,
    Permission.VIEW_AUDIT_EVENTS,
})

_ALL_PERMS = frozenset(Permission)

ROLE_PERMISSIONS: dict[str, frozenset[Permission]] = {
    db.ROLE_WORKER: _WORKER_PERMS,
    db.ROLE_MANAGER: _MANAGER_PERMS,
    db.ROLE_BRANCH_ADMIN: _BRANCH_ADMIN_PERMS,
    db.ROLE_HR: _HR_PERMS,
    db.ROLE_OPS_DIRECTOR: _OPS_DIRECTOR_PERMS,
    db.ROLE_OWNER: _ALL_PERMS,
    db.ROLE_SUPERADMIN: _ALL_PERMS,
}

NETWORK_WIDE_ROLES = frozenset({
    db.ROLE_HR,
    db.ROLE_OPS_DIRECTOR,
    db.ROLE_OWNER,
    db.ROLE_SUPERADMIN,
})

ADMIN_ROLES = frozenset({db.ROLE_OWNER, db.ROLE_SUPERADMIN})


def is_active_user(user) -> bool:
    return bool(user) and user["status"] == db.USER_ACTIVE


def has_permission(user, perm: Permission) -> bool:
    if not is_active_user(user):
        return False
    return perm in ROLE_PERMISSIONS.get(user["role"], frozenset())


def can_access_branch(user, target_branch_id: int | None = None, target_branch_name: str | None = None) -> bool:
    if not is_active_user(user):
        return False
    if user["role"] in NETWORK_WIDE_ROLES:
        return True
    if target_branch_id is not None and user["branch_id"] is not None:
        return int(user["branch_id"]) == int(target_branch_id)
    if target_branch_name is not None:
        return user["branch"] == target_branch_name
    return False


def require_permission(
    user,
    perm: Permission,
    target_branch_id: int | None = None,
    target_branch_name: str | None = None,
):
    if not is_active_user(user):
        raise PermissionDeniedError("Пользователь неактивен или не найден.")
    if not has_permission(user, perm):
        raise PermissionDeniedError("Недостаточно прав для выполнения действия.")
    if (target_branch_id is not None or target_branch_name is not None) and not can_access_branch(
        user, target_branch_id=target_branch_id, target_branch_name=target_branch_name
    ):
        raise PermissionDeniedError("Доступ к чужому филиалу запрещён.")


def can_decide_request(actor, request_author_id: int, request_branch: str) -> tuple[bool, str]:
    if not has_permission(actor, Permission.APPROVE_SHIFT_REQUEST):
        return False, "Недостаточно прав."
    if not can_access_branch(actor, target_branch_name=request_branch):
        return False, "Недостаточно прав для этого филиала."
    if int(actor["telegram_id"]) == int(request_author_id):
        return False, "Нельзя решать собственную заявку."
    return True, ""


def can_change_user_status(viewer, target) -> bool:
    if not has_permission(viewer, Permission.MANAGE_BRANCH_STAFF_STATUS):
        return False
    if int(viewer["telegram_id"]) == int(target["telegram_id"]):
        return False
    if not can_access_branch(viewer, target_branch_id=target["branch_id"], target_branch_name=target["branch"]):
        return False
    if target["role"] in ADMIN_ROLES and viewer["role"] not in ADMIN_ROLES:
        return False
    if target["role"] == db.ROLE_SUPERADMIN and viewer["role"] != db.ROLE_SUPERADMIN:
        return False
    return True


def can_post_comment(
    actor,
    branch_id: int,
    shift_owner_id: int | None,
    is_day_comment: bool,
    has_mentions: bool,
) -> bool:
    if not is_active_user(actor) or not can_access_branch(actor, target_branch_id=branch_id):
        return False
    if is_day_comment or has_mentions:
        return has_permission(actor, Permission.POST_DAY_COMMENT) and (
            not has_mentions or has_permission(actor, Permission.MENTION_USERS)
        )
    if has_permission(actor, Permission.POST_DAY_COMMENT):
        return True
    return (
        has_permission(actor, Permission.COMMENT_OWN_SHIFT)
        and shift_owner_id is not None
        and int(shift_owner_id) == int(actor["telegram_id"])
    )
