# Координация — Смена-бот (урок)

Главная ветка — `main`. Главный терминал части — `smena-bot-urok-main` (папка `/home/room/code/forks/smenabot`).
Код пишут исполнители в своих копиях (git worktree); главный терминал принимает работу и оформляет PR.
Merge пул-реквеста, push в `main` и деплой — только владелец.

## Правила для исполнителей

- Окружение тестов одно на часть: `/home/room/code/forks/smenabot/.venv`. Запуск из своей копии:
  `/home/room/code/forks/smenabot/.venv/bin/python -m pytest -q`. Новый `.venv` и `pip install` не заводить.
- Перед сдачей — свежий `origin/main` в ветку и полный прогон тестов на слитом результате (итог «N/0»).
- Данные о людях: `.env`, `bot_data.db`, `bot.log` не открывать и в ИИ не отдавать. В тестах и фикстурах —
  только выдуманные имена и ID. В логах — без ФИО и текстов сообщений.
- По `AGENTS.md`: смена схемы БД и иерархии ролей — только с согласия владельца.

## Журнал приёмок

| Дата | Ветка | PR | Что | Итог |
| :--- | :--- | :--- | :--- | :--- |
| 2026-10-04 | `chore/cleanup-security` | #1 | порядок в репозитории, проверка прав, экранирование HTML, проверка ввода, тесты | влит владельцем; копия и локальная ветка убраны 03.11 |
| 2026-11-03 | `fix/db-dates-race` (f377460) | #3 | зона A: миграция дат, копия базы, гонка заявок, изоляция тестов | влит владельцем 03.11; копия и ветка убраны 09.11 |
| 2026-11-03 | `fix/bot-flows` (cba81ee) | #4 | зона B: рассылка, отмена, расписание 14 дней, пауза, логи без ID; поверх #3 | влит владельцем 03.11; копия и ветка убраны 09.11 |
| 2026-11-03 | `feat/access-status` (0f46531) | #5 | решения владельца 1/3/4/5: своя заявка, статус пользователя (миграция 2), подтверждение регистрации, без «Гугл»; поверх #4 | влит 09.11 по просьбе владельца (4ff6456), 141/0; копия и ветка убраны 09.11 |
| 2026-11-20 | `feat/miniapp` | #7 | мини-приложение «Календарь» (GitHub Pages) | влит 20.11 |
| 2026-11-23 | `feat/calendar-range` | #8 | запрос на период из календаря (до 7 дней) | влит 23.11 |
| 2026-11-27 | `feat/qr-checkin` (fdac7ae) | #9 | QR-отметка прихода, меняющийся код, миграция 3 | влит 27.11 |
| 2026-12-01 | `feat/qr-geo` (6fdac62) | #10 | основа проверки места: миграция 4, `branch_points`, `/setpoint`, `geo.py`; приём геопозиции сотрудника — следующей задачей (мини-приложение) | влит главным 01.12 (7e58073), 230/0; ПДн: координаты сотрудника не хранятся |
| 2026-12-01 | `feat/checkin-app` (0f129f2) | #11 | Codex: мини-приложение «📷 Отметиться» (сканер QR + гео + sendData), согласие (черновик), привязка телефона (HMAC), /qr убрана, миграция 5 | влит главным 01.12 (b6ec036), 269/0, мутация 29 падений; ПДн: координаты и метка не хранятся |
| 2026-12-01 | `feat/attendance-report` (45fb5c7) | #12 | Codex: «📊 Посещаемость» для руководства, 7 дней, без миграций | влит главным 01.12 (9edb401), 283/0, мутация ок |
| 2026-12-01 | `feat/point-screen` (fc385e5) | #13 | agy: экран точки /screen, QR картинкой раз в 15 с, qrcode+pypng; конфликты с #11/#12 разрешил сам | влит главным 01.12 (2c480aa), 295/0, мутация ок |

## Зоны исполнителей

| С | Исполнитель | Ветка | Файлы | Статус |
| :--- | :--- | :--- | :--- | :--- |
| 2026-11-03 | аудит (3 агента, только чтение) | — | весь код | готов, итог в `docs/AUDIT-2026-11-03.md` |
| 2026-11-03 | исполнитель A | своя копия | `db.py`: миграции, `_connect`/пути, `decide_request`, `set_shift`; `shifts.py`; `tests/conftest.py`, `tests/test_shifts.py`, `tests/test_db.py` | сдано, PR #3 |
| 2026-11-03 | исполнитель B | своя копия | `bot.py`; в `db.py` только `get_user_schedule`, `get_branch_schedule`, `get_request_recipients`; `tests/test_flows.py` и новые тесты; `README.md`, `.gitignore`, `.env.example` | сдано, PR #4 |
| 2026-11-03 | исполнитель C | своя копия поверх #4 | весь код | сдано, PR #5 |

Порядок приёмки: сначала A, затем B поверх A (B опирается на «`decide_request` → `None`, если заявка уже обработана»).

## Известное

- 2026-11-03: на чистом `main` красный `tests/test_shifts.py::test_migration_of_old_database` (35/1).
  `parse_date` без года берёт следующий год, если дата прошла больше 30 дней назад; тест опирается на
  `date.today()` и после 31.10 видит «01.10» как 2027 год.
  Закрыто в #3 (`shifts._today()` подменяется в тестах); на `main` 4ff6456 — 141/0.

- 2026-12-01: зоны — A Codex `feat/checkin-app` (bot.py отметка, db.py миграция 5, webapp/checkin.html); B agy `feat/point-screen` (point_screen.py, /screen, /start scr_…, requirements.txt), миграций не делает. Порядок вливания: A, затем B поверх.
- 2026-12-07: урок — два исполнителя на одних файлах бота: ученик (Antigravity на своём ноутбуке, ветки `zadacha-N`) и окно ученика (копия `smenabot-uchenik`, ветки `uchenik/*`, код — agy в коробке). Развод: одна задача за раз; перед задачей через окно ученик сохраняет и отправляет свою ветку; окно стартует от свежего `origin/main` или от ветки ученика; окно не пушит и не вливает — приёмка и вливание за главным. База, роли, удаление — только с «да» учителя.
- 2026-12-07: #14 `uchenik/core-api-fix` (607073b) влит в ветку ученика `feat/core-api-android` (f5e50fb), НЕ в main: свежий main + зависимости сервера (fastapi, uvicorn, pydantic, PyJWT), 317/0. Ветка ученика — сервер будущего приложения (api/, core/, база v6: 14 таблиц, 3 новые роли), написан его Antigravity за один запрос; в main ждёт решения учителя по базе и ролям.
- 2026-12-07: #15 `uchenik/invite-no-overwrite` (6c02e05, 318/0) и #16 `uchenik/roles-check` (c22518e, 319/0) влиты в ветку ученика `feat/core-api-android` (3e17c05), НЕ в main: приглашение не перезаписывает зарегистрированного; `/auth/invite` берёт пользователя из подписанного Telegram initData.
- 2026-12-07: #17 `uchenik/app-login` (d1a5cfe, 329/0) влит в ветку ученика `feat/core-api-android` (de5a3a7), НЕ в main: вход в приложение через бота (одноразовый код 5 минут, подтверждение в боте, без новых таблиц). Открыто: сверка короткого кода против чужой ссылки входа.
- 2026-12-07: #18 `feat/core-api-android` (de5a3a7, 329/0) влит в main (fa798e4) — решение владельца 07.12 «да» на базу v6 (14 таблиц, `users.branch_id`, `users.created_at`) и роли Кадровик / Опер. директор / Владелец сети. Внутри: `api/`, `core/`, `/live`, `/invite`, вход в приложение через бота. Проверка главного окна: тесты на main 329/0, права на всех адресах, SQL, секреты, имена в тестах; второе мнение не получено (Codex — лимит, Antigravity — пустой ответ). Открыто: сверка кода при входе (#17), `GET /knowledge` без проверки филиала, Android-клиента нет. В Telegram не проверено. Копия `smenabot-uchenik` убрана.
- 2026-12-11: #19 `feat/app-screen` (eba4de9, 331/0) влит в main (6685959) — урок 11.12, по просьбе учителя сделал главный терминал сам: `webapp/app.html` (макет ученика, сделанный его ИИ, разметка без изменений) + кнопка «📱 Приложение (демо)» рядом с «🗓 Календарь»; сверху смены на 5 дней из ссылки кнопки (только даты и время), остальное — выдуманные данные. Проверено учеником на телефоне на уроке. Открыто: нет кнопки «Отметиться» на экране; переключатель ролей в демо — на стороне страницы.
- 2026-12-14: #20 `feat/app-screen-v2` (69359de, 332/0) merged to main (2c931b8) — lesson 14.12, done by the main terminal at the teacher's request: second version of `webapp/app.html` from the student's draft and spec. Real data: today's shift, next shift, cards, month calendar (dates and times from the button link only). «Я пришёл» opens `checkin.html`. «Кто на смене», «Опоздания», «Табель» are a labelled example with invented people. Checked in a browser at 390 px; NOT checked on a phone in Telegram (first: «Я пришёл» → scanner → answer in the bot). Open: «Я ушёл» (the bot records arrivals only), the employee's own branch, Kazakh wording to be read by a speaker.
- 2026-12-14: #21 `feat/app-style` (e15223e, 332/0) merged to main — lesson 14.12, main terminal at the teacher's request: the app page restyled after the coffee ordering app (Onest, cobalt and lemon, large radii, motion, haptics). Values were read from that app's theme; no logo, mascot or photos copied. Data and check-in unchanged. NOT checked on a phone in Telegram.
- 2026-12-18: #22 `fix/api-branch-check` (d9af3fd, 347/0) merged to main (5069d61) by the main terminal. `GET /api/v1/knowledge?branch_id=` and `POST /api/v1/assistant/ask` now check the branch (`require_permission(VIEW_KNOWLEDGE, target_branch_id)`): own branch, or any branch for network-wide roles (hr, ops_director, owner, superadmin); others get 403. 15 new tests, invented data. Tests run by the main terminal on the PR head. Found, not fixed: (1) `GET /knowledge` without `branch_id` for a non-network user with no branch shows all branches; (2) a branch_admin can revoke an invite with no branch (`DELETE /invites/{id}`); (3) `add_colleague_link` / `add_manager_team_link` do not check that the users belong to the branch (no route yet); (4) ops_director can generate timesheets for any branch (maybe intended). Closes the #18 open point about `/knowledge`.
- 2026-12-18: zone — `feat/nfc-checkin` (worker, draft PR, merge only after the lesson): `nfc.py`, `/nfc`, `/start nfc_…`, `webapp/checkin.html` NFC mode, the shared check-in path in `bot.py`. No DB change. Nobody else in `bot.py` check-in code or `checkin.html` until it is merged.
- 18.12 lesson: student window (teaching/test-16) works in copy `smenabot-uchenik`, branch `uchenik/nfc-1812` from `feat/nfc-checkin` 702cf20. Zone: check-in code in bot.py and webapp/checkin.html belongs to this branch until the lesson ends; the PR #23 worker does not push to feat/nfc-checkin. After acceptance, main window brings uchenik/nfc-1812 into PR #23.
- 18.12 #23 `feat/nfc-checkin` merged as 585734c (head a1ce06d, my run 471/0). NFC sticker check-in + the student's lesson rules (90 m + accuracy on place, ≤190 m questionable, farther refused, no geolocation refused without naming the reason; same for QR and NFC). The student's window did not commit — his diff went in unchanged as 9789243 by the worker. Not fixed: REST POST /api/v1/qr/checkin (core/schedules.py) does not apply rules 3–4; refusal runs before «already checked in»; bind_device before the place check; branch point not set → still recorded (student's homework). NFC zone closed.
- 2026-12-26: #24 `pravila` (1497de1, 471/0) merged to main (96cccfa) — the student's PR: shared AI rules (`AGENTS.md`, replaces the old one), `docs/` board, memory, facts, lean code rules, 6 skills in `.agents/skills`. No bot code. Decision: check-in by a button in the app, NFC backup, QR hidden, its code stays. From now on the board is `docs/DOSKA.md` in main.
