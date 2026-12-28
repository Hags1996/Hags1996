"""Компактные Pydantic v2 DTO и строгая валидация входных данных."""
from datetime import date
import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

import db

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HTML_TAG_RE = re.compile(r"<\s*/?\s*[a-zA-Z][^>]*>|javascript:|on(?:error|load|click)\s*=", re.IGNORECASE)
_SQLI_RE = re.compile(
    r"(?:--|/\*|\*/|;\s*(?:DROP|DELETE|UPDATE|INSERT|ALTER|UNION|SELECT)\b|\bUNION\s+ALL\s+SELECT\b|'\s+OR\s+'?1'?\s*=\s*'?1)",
    re.IGNORECASE,
)


def _check_safe_text(v: str) -> str:
    s = v.strip()
    if not s or "\x00" in s:
        raise ValueError("Пустая или некорректная строка.")
    if _HTML_TAG_RE.search(s) or _SQLI_RE.search(s):
        raise ValueError("Недопустимые символы в тексте.")
    return s


def _check_iso_date(v: str) -> str:
    if not _DATE_RE.fullmatch(v):
        raise ValueError("Дата должна быть в формате ГГГГ-ММ-ДД.")
    date.fromisoformat(v)
    return v


def _check_month(v: str) -> str:
    if not _MONTH_RE.fullmatch(v):
        raise ValueError("Месяц должен быть в формате ГГГГ-ММ.")
    date.fromisoformat(f"{v}-01")
    return v


def _check_hex64(v: str) -> str:
    if not _HEX64_RE.fullmatch(v):
        raise ValueError("Ожидается 64-символьный hex идентификатор устройства.")
    return v


def _check_branch_code(v: str) -> str:
    return db.normalize_branch_code(v)


SafeShortStr = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_check_safe_text)]
SafeMediumStr = Annotated[str, Field(min_length=1, max_length=500), AfterValidator(_check_safe_text)]
SafeLongStr = Annotated[str, Field(min_length=1, max_length=4000), AfterValidator(_check_safe_text)]
IsoDateStr = Annotated[str, AfterValidator(_check_iso_date)]
MonthStr = Annotated[str, AfterValidator(_check_month)]
Hex64Str = Annotated[str, AfterValidator(_check_hex64)]
BranchCodeStr = Annotated[str, AfterValidator(_check_branch_code)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Auth ---
class InviteRedeemRequest(StrictModel):
    token: str = Field(min_length=8, max_length=128)
    # Кто регистрируется — только из подписанного Telegram initData, не из голого числа.
    init_data: str = Field(min_length=10, max_length=4096)
    full_name: SafeShortStr
    position: SafeShortStr
    device_tag: Hex64Str
    new_branch_name: SafeShortStr | None = None
    new_branch_address: str = Field(default="", max_length=160)

    @model_validator(mode="after")
    def validate_address(self):
        if self.new_branch_address and (
            _HTML_TAG_RE.search(self.new_branch_address) or _SQLI_RE.search(self.new_branch_address)
        ):
            raise ValueError("Недопустимый адрес.")
        return self


class TelegramAuthRequest(StrictModel):
    init_data: str = Field(min_length=10, max_length=4096)
    device_tag: Hex64Str


class AppLoginStartRequest(StrictModel):
    device_tag: Hex64Str


class AppLoginStartResponse(BaseModel):
    code: str
    start_param: str
    link: str | None
    expires_in: int


class AppLoginPollRequest(StrictModel):
    code: str = Field(pattern=r"^[A-Za-z0-9_-]{32}$")
    device_tag: Hex64Str


class RefreshRequest(StrictModel):
    refresh_token: str = Field(min_length=20, max_length=2048)
    device_tag: Hex64Str


class LogoutRequest(StrictModel):
    refresh_token: str = Field(min_length=20, max_length=2048)


class UserDto(BaseModel):
    telegram_id: int
    full_name: str
    branch: str
    branch_id: int | None
    position: str
    role: str
    status: str
    employee_code: str = ""


class TokenPairResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserDto


# --- Branches & Invites ---
class BranchCreateRequest(StrictModel):
    name: SafeShortStr
    address: str = Field(default="", max_length=160)
    branch_code: BranchCodeStr | None = None


class BranchUpdateRequest(StrictModel):
    name: SafeShortStr | None = None
    address: str | None = Field(default=None, max_length=160)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)


class InviteCreateRequest(StrictModel):
    target_role: Literal[
        "worker", "manager", "branch_admin", "hr", "ops_director", "owner", "superadmin"
    ] = db.ROLE_WORKER
    branch_id: int | None = Field(default=None, gt=0)
    ttl_seconds: int = Field(default=86_400, gt=0, le=30 * 86_400)
    max_uses: int | None = Field(default=None, ge=1, le=500)
    note: str = Field(default="", max_length=120)


class UserRoleUpdateRequest(StrictModel):
    role: Literal["worker", "manager", "branch_admin", "hr", "ops_director", "owner", "superadmin"]


class UserStatusUpdateRequest(StrictModel):
    active: bool


# --- Calendar & Requests & QR ---
class ShiftRequestCreate(StrictModel):
    dates: list[IsoDateStr] = Field(min_length=1, max_length=7)
    desired_time: SafeShortStr


class RequestDecisionRequest(StrictModel):
    approve: bool


class ShiftAssignRequest(StrictModel):
    user_id: int = Field(gt=0)
    date_str: IsoDateStr
    shift_time: SafeShortStr


class QrCheckinRequest(StrictModel):
    payload: str = Field(min_length=8, max_length=256)
    device_tag: Hex64Str
    ts: int | None = Field(default=None, gt=0)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    acc: float | None = Field(default=None, ge=0.0, le=1_000_000.0)
    auto_assign_shift: bool = True


class ConsentRequest(StrictModel):
    version: str = Field(default="2026-12-01", min_length=3, max_length=32)


class BranchPointRequest(StrictModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)


# --- Comments ---
class CommentCreateRequest(StrictModel):
    target_date: IsoDateStr
    body: SafeMediumStr
    shift_id: int | None = Field(default=None, gt=0)
    mentioned_user_ids: list[int] = Field(default_factory=list, max_length=20)


# --- HR & Analytics ---
class StaffingRateRequest(StrictModel):
    salary_type: Literal["hourly", "per_shift", "fixed_plus_bonus"]
    base_rate: int = Field(ge=0, le=100_000_000)
    bonus_percent_bp: int = Field(default=0, ge=0, le=10_000)
    effective_from: IsoDateStr


class TimesheetGenerateRequest(StrictModel):
    branch_id: int = Field(gt=0)
    date_from: IsoDateStr
    date_to: IsoDateStr
    overwrite_auto: bool = True


class TimesheetUpdateRequest(StrictModel):
    status: Literal["auto", "verified", "adjusted"]
    actual_minutes: int | None = Field(default=None, ge=0, le=1440)
    late_minutes: int | None = Field(default=None, ge=0, le=1440)
    accrued_pay: int | None = Field(default=None, ge=0, le=100_000_000)


class SalesPlanUpsertRequest(StrictModel):
    period_month: MonthStr
    target_amount: int = Field(ge=0, le=1_000_000_000)
    actual_amount: int | None = Field(default=None, ge=0, le=1_000_000_000)


class SalesActualUpdateRequest(StrictModel):
    user_id: int = Field(gt=0)
    period_month: MonthStr
    actual_amount: int = Field(ge=0, le=1_000_000_000)


class BranchRevenueRequest(StrictModel):
    date_str: IsoDateStr
    revenue_amount: int = Field(ge=0, le=1_000_000_000)
    hour_slot: int | None = Field(default=None, ge=0, le=23)


# --- Knowledge & Assistant ---
class KnowledgeCreateRequest(StrictModel):
    category: Literal[
        "about_app", "branch_info", "chain_history", "menu", "processes", "vacancies", "checklist"
    ]
    title: SafeShortStr
    content: SafeLongStr
    branch_id: int | None = Field(default=None, gt=0)
    order_index: int = Field(default=0, ge=0, le=10_000)


class ChecklistCompleteRequest(StrictModel):
    date_str: IsoDateStr
    notes: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def validate_notes(self):
        if self.notes and (_HTML_TAG_RE.search(self.notes) or _SQLI_RE.search(self.notes)):
            raise ValueError("Недопустимый текст заметки.")
        return self


class AssistantAskRequest(StrictModel):
    question: SafeMediumStr
    branch_id: int | None = Field(default=None, gt=0)
