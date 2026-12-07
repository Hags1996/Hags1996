"""Доменное ядро системы учёта смен, аналитики и корпоративного портала."""


class DomainError(Exception):
    """Базовое доменное исключение."""


class PermissionDeniedError(DomainError):
    """Недостаточно прав или нарушение изоляции филиала."""


class ValidationDomainError(DomainError):
    """Невалидные входные данные."""


class ConflictError(DomainError):
    """Конфликт состояния (повторная обработка, дубликат и т. п.)."""


class NotFoundError(DomainError):
    """Запрашиваемая сущность не найдена."""


class InviteInvalidError(DomainError):
    """Приглашение недействительно, истекло, отозвано или исчерпано."""
