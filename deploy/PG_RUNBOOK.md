# PostgreSQL Runbook (Stage B, PR 2)

Прод-выкатка на VM выполняется ТОЛЬКО после ревью зелёного PR 2 и явной
команды оператора. Этот документ — порядок действий и откат.

## 1. Что меняется

- Стор `kristina_memory.db` (PersistentMemory + dialogue_state /
  intention_cycle / telegram_runtime) получает PostgreSQL-бэкенд:
  `KRISTINA_DATABASE_URL` (фолбэк `DATABASE_URL`) с DSN
  `postgresql://user:pass@host:5432/dbname`.
- Мозг (kristina_state.db, brain-core) остаётся на SQLite — Stage B его не
  трогает.
- Таблицы `creative_diary`, `telegram_proactive_history` и `person_op_log`
  (Stage C) принадлежат схеме стора: писатели идут через PersistentMemory /
  PGSyncFacade, raw-sqlite3 в kristina_memory.db не осталось, мигратор
  покрывает все таблицы схемы. Докат Stage-C таблиц на проде, где 14
  таблиц уже живут в PG, — ТОЛЬКО фильтром:
  `python scripts/migrate_sqlite_to_pg.py --tables creative_diary,telegram_proactive_history`
  (полный прогон перезаписал бы живые PG-строки через `ON CONFLICT DO UPDATE`).
- Скоупинг мозга (identity_scope): интеракции → `person:{person_id}`,
  аноним/гость → `person:anon` (Leaky Bucket), сон/REM/фоновые тики →
  `kristina:core`.

## 2. Зависимости

`requirements.txt` ставит оба драйвера:

- `psycopg[pool]>=3.1` — синхронный стор revolutionary;
- `asyncpg>=0.29.0` (плюс extra `[postgres]` brain-core) — ленивый
  IdentityGraphReader.

DSN `postgresql://...` валиден для обоих драйверов. Пул открывается с
`statement_timeout=5000` и `lock_timeout=2000` (мс).

Связка с Neuro Studio: `brain_core_runtime` при инициализации
пробрасывает `KRISTINA_DATABASE_URL` в `BRAIN_IDENTITY_DATABASE_URL`,
если последний не задан явно — иначе `IdentityGraphReader` (v1.5.1)
после переключения стора остался бы смотреть в старый SQLite.
Явный `BRAIN_IDENTITY_DATABASE_URL` имеет приоритет.

## 3. Миграция данных

```bash
# 1) сухой прогон: только отчёт, без записи
python scripts/migrate_sqlite_to_pg.py --sqlite kristina_memory.db --dry-run

# 2) боевой прогон (идемпотентен: ON CONFLICT DO UPDATE)
KRISTINA_DATABASE_URL='postgresql://...' \
  python scripts/migrate_sqlite_to_pg.py --sqlite kristina_memory.db

# 3) контрольная сверка (read-only)
KRISTINA_DATABASE_URL='postgresql://...' \
  python scripts/migrate_sqlite_to_pg.py --sqlite kristina_memory.db --verify-only
```

Инварианты мигратора (проверены тестами `tests/test_migrator.py`):

- выгрузка `ORDER BY rowid ASC`, явные значения `rowid` копируются туда, где
  в PG-схеме есть `rowid BIGSERIAL` (`dialogue_proactive_claims`) —
  `ORDER BY rowid` после переезда идентичен;
- после копирования `setval(pg_get_serial_sequence(...))` для КАЖДОЙ
  serial-колонки (`messages.id`, `persons.person_id`,
  `dialogue_proactive_claims.rowid`) — новые строки получают MAX+1;
- канонический SHA-256 считается только по реальным колонкам схемы SQLite
  (синтетический PG `rowid` в дайджест не входит);
- строки отчёта: `table | rows | sqlite_sha256 | pg_sha256 | MATCH`;
  любой MISMATCH → exit code 1.

## 4. Переключение прод-процесса

1. Остановить сервис: `sudo systemctl stop kristina-bot`.
2. Финальный бэкап: датированная КОПИЯ `kristina_memory.db.<timestamp>`
   с `chmod 444` СТРОГО на копию (хранить >= 48ч). Рабочий
   `kristina_memory.db` остаётся rw (`600`, владелец `kristina`): права
   `444` дали бы `readonly database` любым sqlite-писателям этого файла
   (после Stage C raw-писателей активного контура не осталось, но файл
   продолжают читать снапшоты и мигратор).
3. Прогнать миграцию (шаг 3), дождаться `RESULT: OK`.
4. Прописать `KRISTINA_DATABASE_URL=postgresql://...` в
   `/opt/kristina-revolutionary/.env` — это фактический env-файл сервиса
   (python-dotenv из bot.py; systemd-юнит без EnvironmentFile), `chmod 600`,
   владелец `kristina:kristina`, запись идемпотентная без дублей строк.
   Тот же DSN как `BRAIN_IDENTITY_DATABASE_URL` — в
   `/opt/kristina-revolutionary/.observatory.env` (`chmod 600`), затем
   ОБЯЗАТЕЛЬНО `systemctl restart kristina-observatory`:
   `build_identity_reader()` открывается один раз на старте процесса.
5. `sudo systemctl start kristina-bot` и проверить:
   - бэкенд: коннекты процесса к `127.0.0.1:5432` и `pg_stat_activity`;
   - логи: `✅ База данных готова: PostgreSQL`;
   - диалог в Telegram: ответ, повторный запрос не дублирует реплику;
   - `python scripts/migrate_sqlite_to_pg.py --verify-only` → `RESULT: OK`.

Примечание о логах: python пишет в journald блок-буфером — строки старта
могут всплывать только при остановке процесса (замерено 2026-11-30).
Для немедленных логов рекомендуется `PYTHONUNBUFFERED=1`
(`Environment=PYTHONUNBUFFERED=1` в юните или export в env-файле).

## 5. Откат

1. `sudo systemctl stop kristina-bot`.
2. Убрать `KRISTINA_DATABASE_URL` из env сервиса.
3. `sudo systemctl start kristina-bot` — стор вернётся на SQLite-файл,
   который не менялся с момента переключения (пишет уже PG).
4. При необходимости откатить код: `git revert` мержа PR 2 и повторить
   перезапуск.

## 6. CI

`.github/workflows/ci.yml` поднимает `postgres:16` сервис и передаёт
`TEST_DATABASE_URL`; PG-интеграционные тесты
(`tests/test_pg_sync_facade.py`, `tests/test_migrator.py`,
`tests/test_pg_store_smoke.py`) выполняются в CI. Локально они
пропускаются без `TEST_DATABASE_URL` и `psycopg`.
