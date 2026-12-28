"""Тесты каркаса второго бота (oper_bot/): права доступа и защита токена."""
import pytest

import db
from conftest import ADMIN_ID, FIXED_TODAY, run
from oper_bot.bot import get_oper_token, has_oper_access


def test_oper_bot_token_validation(monkeypatch):
    monkeypatch.delenv("OPER_BOT_TOKEN", raising=False)
    monkeypatch.setenv("BOT_TOKEN", "111:MAIN")
    with pytest.raises(RuntimeError):
        get_oper_token()

    # Нельзя запускать опер-бот на том же токене, что и основной бот
    monkeypatch.setenv("OPER_BOT_TOKEN", "111:MAIN")
    with pytest.raises(RuntimeError):
        get_oper_token()

    monkeypatch.setenv("OPER_BOT_TOKEN", "222:OPER")
    assert get_oper_token() == "222:OPER"


def test_oper_bot_access_by_role_and_status(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "oper.db"))
    run(db.init_db(ADMIN_ID, today=FIXED_TODAY))

    run(db.add_user(201, "Тест Один", "Абая", "Официант", db.ROLE_WORKER, db.USER_ACTIVE))
    run(db.add_user(301, "Тест Два", "Абая", "Менеджер", db.ROLE_MANAGER, db.USER_ACTIVE))
    run(db.add_user(601, "Тест Опер", db.NO_BRANCH, "COO", db.ROLE_OPS_DIRECTOR, db.USER_ACTIVE))
    run(db.add_user(602, "Тест Уволен", db.NO_BRANCH, "COO", db.ROLE_OPS_DIRECTOR, db.USER_INACTIVE))
    run(db.add_user(701, "Тест Владелец", db.NO_BRANCH, "Owner", db.ROLE_OWNER, db.USER_ACTIVE))

    assert not has_oper_access(None)
    assert not has_oper_access(run(db.get_user(201)))
    assert not has_oper_access(run(db.get_user(301)))
    assert not has_oper_access(run(db.get_user(602)))
    assert has_oper_access(run(db.get_user(601)))
    assert has_oper_access(run(db.get_user(701)))
    assert has_oper_access(run(db.get_user(ADMIN_ID)))
