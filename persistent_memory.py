import os
import re
import sqlite3
import json
from datetime import datetime, timedelta, timezone
import threading
from collections.abc import Sequence
from typing import List, Dict, Optional

DB_PATH = "kristina_memory.db"


def parse_account(session_id) -> Optional[tuple]:
    """Identity key for a stored session: (provider, external_id) or None.

    Session ids are JSON [channel, chat_id, user_id] — the USER id (slot 2)
    is the account key, so one person's dm, group threads and legacy
    ``user_<id>`` web sessions resolve to the same identity. Legacy ids give
    (web, <id>). Unparseable or anonymous sessions return None and never
    enter person-scoped memory.
    """
    if not session_id:
        return None
    try:
        parts = json.loads(session_id)
        if isinstance(parts, list) and len(parts) >= 3 and str(parts[2] or ""):
            return (str(parts[0] or "web"), str(parts[2]))
    except (ValueError, TypeError):
        pass
    if isinstance(session_id, str) and session_id.startswith("user_") and len(session_id) > 5:
        return ("web", session_id[5:])
    return None

_PURGEABLE_PERSON_TABLES = (
    "messages",
    "messages_archive",
    "cognitive_interests",
    "sessions",
    "dialogue_states",
    "dialogue_events",
    "dialogue_proactive_claims",
    "agent_intentions",
    "telegram_user_preferences",
    "telegram_session_preferences",
    "telegram_private_chats",
    "telegram_proactive_history",
)


class PersistentMemory:
    """Синхронное хранилище диалогов: SQLite (по умолчанию) или PostgreSQL.

    Stage B (PR 2): если задан KRISTINA_DATABASE_URL (фолбэк DATABASE_URL) с
    DSN ``postgresql://...``, стор работает через ``database.pg_sync_facade``:
    тот же набор SQL, синхронные транзакции на арендованном коннекте пула.
    """
    
    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._local = threading.local()
        self._pg = None
        dsn = os.getenv("KRISTINA_DATABASE_URL") or os.getenv("DATABASE_URL") or ""
        if dsn.lower().startswith(("postgresql://", "postgres://")):
            from database.pg_sync_facade import PGSyncFacade
            self._pg = PGSyncFacade(dsn)
            self._pg.open(wait=True)
        self._init_db()
    
    def _get_connection(self):
        """Получить соединение с БД (потокобезопасно)"""
        if self._pg is not None:
            if not hasattr(self._local, 'pg_connection'):
                self._local.pg_connection = self._pg.connection()
            return self._local.pg_connection
        if not hasattr(self._local, 'connection'):
            self._local.connection = sqlite3.connect(self.db_path, check_same_thread=False)
            self._local.connection.row_factory = sqlite3.Row
        return self._local.connection
    
    def _init_db(self):
        """Инициализация базы данных"""
        if self._pg is not None:
            # Схема PG поставляется database.schema_pg целиком (DDL модулей
            # init_tables рассчитан на SQLite-конкретику вроде AUTOINCREMENT).
            from database.schema_pg import create_all
            with self._pg.transaction() as conn:
                create_all(conn)
                self._migrate_identity(conn)
            self._apply_ttl()
            print("✅ База данных готова: PostgreSQL")
            return
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        # Основная таблица сообщений
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                speaker TEXT,
                channel TEXT DEFAULT 'unknown',
                timestamp TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Таблица сессий
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                user_name TEXT,
                channel TEXT,
                voice_preference TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                last_active DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS cognitive_interests (
                session_id TEXT PRIMARY KEY,
                topic TEXT NOT NULL,
                reflection TEXT NOT NULL,
                source_quote TEXT NOT NULL,
                source_message_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_session ON messages(session_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_timestamp ON messages(timestamp)")

        # Идентичность: person = человек, account = его канал (tg id / web id).
        # Схема и правила: docs/memory-identity.md
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS persons (
                person_id INTEGER PRIMARY KEY AUTOINCREMENT,
                display_name TEXT,
                created_at TEXT NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS person_accounts (
                provider TEXT NOT NULL,
                external_id TEXT NOT NULL,
                person_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (provider, external_id)
            )
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_person_accounts_person ON person_accounts(person_id)"
        )
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS session_persons (
                session_id TEXT PRIMARY KEY,
                person_id INTEGER NOT NULL
            )
        """)

        # Stage C: журнал операций над персонами (контракт IdentityGraphReader:
        # SELECT person_id, op, created_at ... ORDER BY id DESC; COUNT(*) WHERE op=).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS person_op_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_id INTEGER NOT NULL,
                op TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_person_op_log_person ON person_op_log(person_id)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_person_op_log_op ON person_op_log(op)"
        )

        # Stage C: бывшие raw-sqlite фичи теперь живут в общем сторе.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS creative_diary (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                theme TEXT NOT NULL,
                thought TEXT NOT NULL,
                mood TEXT NOT NULL,
                state_json TEXT NOT NULL,
                published_at TEXT,
                publish_target TEXT
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS telegram_proactive_history (
                chat_id INTEGER PRIMARY KEY CHECK (chat_id > 0),
                last_proactive_at TEXT,
                recent_messages_json TEXT NOT NULL DEFAULT '[]'
            )
        """)

        # C1: персональное состояние проактива — ключ кулдауна person_id
        # (контракт 2026-11-29, п. 3): кросс-канальные last_interaction_at /
        # last_active_account_id и персональный last_proactive_at. TEXT-времена
        # как во всём сторе (инвариант паритета схем).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS person_proactive_state (
                person_id INTEGER PRIMARY KEY,
                last_interaction_at TEXT,
                last_active_account_id TEXT,
                last_proactive_at TEXT,
                updated_at TEXT NOT NULL
            )
        """)

        # C2 (режим 1): выжимка стабильных фактов и границ общения — после
        # дистилляции сырые логи переписки физически стираются
        # (docs/ttl-two-mode-spec.md, I1/I2).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS person_semantic_digest (
                person_id INTEGER PRIMARY KEY,
                digest TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
        """)

        # Этап D: журнал LLM-судьи (advisory). Append-only: повторная оценка
        # события дописывает строку (I5), вердикты ни на что не влияют (I6).
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS judge_verdicts (
                id INTEGER PRIMARY KEY,
                person_id INTEGER,
                event_id TEXT NOT NULL,
                q_type TEXT NOT NULL,
                verdict TEXT NOT NULL,
                score REAL NOT NULL DEFAULT 0,
                comment TEXT,
                created_at TEXT NOT NULL
            )
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_judge_verdicts_created"
            " ON judge_verdicts(created_at)"
        )

        # Stage C2: TTL архивирует сообщения сюда вместо удаления.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS messages_archive (
                id INTEGER PRIMARY KEY,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                speaker TEXT,
                channel TEXT DEFAULT 'unknown',
                timestamp TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_archive_session"
            " ON messages_archive(session_id)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_archive_timestamp"
            " ON messages_archive(timestamp)"
        )

        self._migrate_identity(conn)
        self._apply_ttl()
        
        from intention_cycle import init_tables
        init_tables(conn)
        from dialogue_state import init_tables as init_dialogue_tables
        init_dialogue_tables(conn)
        from telegram_runtime import init_tables as init_telegram_tables
        init_telegram_tables(conn)
        conn.commit()
        conn.close()
        print(f"✅ База данных готова: {self.db_path}")
    
    def _log_person_op(self, conn, person_id: int, op: str) -> None:
        """Zero-PII журнал операций над персонами (Stage C2).

        Только числовой person_id, код операции и UTC ISO-время: никаких
        внешних id, имён и текстов. Читается IdentityGraphReader (v1.5.2).
        """
        conn.execute(
            "INSERT INTO person_op_log (person_id, op, created_at) VALUES (?, ?, ?)",
            (int(person_id), str(op), datetime.now(timezone.utc).isoformat()),
        )

    def _apply_ttl(self) -> None:
        """TTL действует одинаково на обоих бэкендах."""
        ttl = os.getenv("KRISTINA_MEMORY_TTL_DAYS", "")
        if str(ttl).isdigit() and int(ttl) > 0:
            self.purge_older_than(int(ttl))

    def account_id_for(self, session_id: str) -> Optional[str]:
        """Delivery handle of the session's account: 'provider:external_id' or None."""
        account = parse_account(session_id)
        if account is None:
            return None
        return f"{account[0]}:{account[1]}"

    def record_person_interaction(self, session_id: str, conn=None) -> Optional[int]:
        """Кросс-канальное касание (контракт 2026-11-29, п. 3): любое входящее
        или исходящее сообщение в любом слинкованном аккаунте обновляет
        last_interaction_at и last_active_account_id человека."""
        person_id = self.resolve_person_id(session_id, conn=conn)
        if person_id is None:
            return None
        account_id = self.account_id_for(session_id)
        if account_id is None:
            return None
        own = conn if conn is not None else self._get_connection()
        now_iso = datetime.now(timezone.utc).isoformat()
        own.execute(
            "INSERT INTO person_proactive_state"
            " (person_id, last_interaction_at, last_active_account_id, updated_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (person_id) DO UPDATE SET"
            " last_interaction_at = excluded.last_interaction_at,"
            " last_active_account_id = excluded.last_active_account_id,"
            " updated_at = excluded.updated_at",
            (person_id, now_iso, account_id, now_iso),
        )
        if conn is None:
            own.commit()
        return person_id

    def record_person_proactive(self, session_id: str, conn=None) -> Optional[int]:
        """Персональный кулдаун проактива: факт пинга фиксируется по person_id,
        а не по chat_id (перенос ключа кулдауна, контракт п. 3)."""
        person_id = self.resolve_person_id(session_id, conn=conn)
        if person_id is None:
            return None
        own = conn if conn is not None else self._get_connection()
        now_iso = datetime.now(timezone.utc).isoformat()
        own.execute(
            "INSERT INTO person_proactive_state (person_id, last_proactive_at, updated_at)"
            " VALUES (?, ?, ?)"
            " ON CONFLICT (person_id) DO UPDATE SET"
            " last_proactive_at = excluded.last_proactive_at,"
            " updated_at = excluded.updated_at",
            (person_id, now_iso, now_iso),
        )
        if conn is None:
            own.commit()
        return person_id

    def get_person_proactive_state(self, person_id: int) -> Optional[dict]:
        """Состояние проактива человека; None — пока пусто (нет строки)."""
        conn = self._get_connection()
        row = conn.execute(
            "SELECT last_interaction_at, last_active_account_id, last_proactive_at"
            " FROM person_proactive_state WHERE person_id = ?",
            (int(person_id),),
        ).fetchone()
        if row is None:
            return None
        return {
            "person_id": int(person_id),
            "last_interaction_at": row[0],
            "last_active_account_id": row[1],
            "last_proactive_at": row[2],
        }

    def insert_judge_verdict(
        self,
        *,
        person_id: Optional[int],
        event_id: str,
        q_type: str,
        verdict: str,
        score: float,
        comment: str,
    ) -> int:
        """Этап D: строка журнала LLM-судьи (append-only, I5).

        Вердикты — только для разбора (I6): никакой контур не читает их
        для доставки, порогов или обучения.
        """
        conn = self._get_connection()
        now_iso = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "INSERT INTO judge_verdicts"
            " (person_id, event_id, q_type, verdict, score, comment, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(person_id) if person_id is not None else None,
                str(event_id),
                str(q_type),
                str(verdict),
                float(score),
                str(comment),
                now_iso,
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)

    def get_judge_verdicts(self, event_id: str) -> list:
        """Журнал судьи по событию (для разбора/тестов; append-only I5)."""
        conn = self._get_connection()
        rows = conn.execute(
            "SELECT id, person_id, q_type, verdict, score, comment, created_at"
            " FROM judge_verdicts WHERE event_id = ? ORDER BY id",
            (str(event_id),),
        ).fetchall()
        return [
            {
                "id": r[0],
                "person_id": r[1],
                "q_type": r[2],
                "verdict": r[3],
                "score": r[4],
                "comment": r[5],
                "created_at": r[6],
            }
            for r in rows
        ]

    def session_id_for_account(self, account_id: str) -> Optional[str]:
        """Существующая сессия аккаунта ``provider:external_id`` (самая свежая).

        C1-срез 2: роутинг доставки проактива должен попадать в СУЩЕСТВУЮЩИЙ
        тред аккаунта (легаси ``user_<id>`` или JSON-сессия), а не плодить
        параллельный рядом. None — сессий этого аккаунта в сторе ещё нет.
        """
        if not isinstance(account_id, str) or ":" not in account_id:
            return None
        provider, _, ext = account_id.partition(":")
        if not provider or not ext:
            return None
        account = (provider, ext)
        person_id = self._lookup_person_id(account)
        if person_id is None:
            return None
        conn = self._get_connection()
        rows = conn.execute(
            "SELECT session_id FROM session_persons WHERE person_id = ?", (person_id,)
        ).fetchall()
        candidates = [r[0] for r in rows if parse_account(r[0]) == account]
        best, best_ts = None, None
        for sid in candidates:
            row = conn.execute(
                "SELECT MAX(timestamp) FROM messages WHERE session_id = ?", (sid,)
            ).fetchone()
            ts = row[0] if row is not None else None
            if best is None or (ts is not None and (best_ts is None or ts > best_ts)):
                best, best_ts = sid, ts
        return best

    def resolve_person_id(self, session_id: str, conn=None) -> Optional[int]:
        """person_id for a session; auto-registers new accounts (idempotent).

        One person, one memory scoped to identity: the same numeric external
        id across providers (legacy web user_<id> + telegram) maps to ONE
        person; different telegram ids are different people (measured
        2026-11-29: two accounts shared one memory block and their names and
        topics merged — the «Крис/Иван» incident).
        """
        account = parse_account(session_id)
        if account is None:
            return None
        provider, external_id = account
        own = conn if conn is not None else self._get_connection()
        row = own.execute(
            "SELECT person_id FROM person_accounts WHERE provider = ? AND external_id = ?",
            (provider, external_id),
        ).fetchone()
        if row is not None:
            person_id = row[0]
        else:
            linked = own.execute(
                "SELECT person_id FROM person_accounts WHERE external_id = ? LIMIT 1",
                (external_id,),
            ).fetchone()
            if linked is not None:
                person_id = linked[0]
            else:
                created = own.execute(
                    "INSERT INTO persons (created_at) VALUES (?) RETURNING person_id",
                    (datetime.now(timezone.utc).isoformat(),),
                )
                person_id = created.fetchone()[0]
            own.execute(
                "INSERT INTO person_accounts"
                " (provider, external_id, person_id, created_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (provider, external_id) DO NOTHING",
                (provider, external_id, person_id, datetime.now(timezone.utc).isoformat()),
            )
        own.execute(
            "INSERT INTO session_persons (session_id, person_id) VALUES (?, ?)"
            " ON CONFLICT (session_id) DO NOTHING",
            (session_id, person_id),
        )
        if conn is None:
            # standalone-вызов: sqlite3 молча открывает транзакцию на INSERT,
            # и незакоммиченная она ломает последующий BEGIN IMMEDIATE в
            # save_exchange (measured: 63 теста падали на «cannot start a
            # transaction within a transaction»)
            own.commit()
        return person_id

    def _migrate_identity(self, conn) -> None:
        """Idempotent backfill: map every stored session to its person."""
        for row in conn.execute("SELECT DISTINCT session_id FROM messages").fetchall():
            self.resolve_person_id(row[0], conn=conn)

    def _lookup_person_id(self, account) -> Optional[int]:
        """person_id без автосоздания (для forget/link — не плодим ghost-person)."""
        if account is None:
            return None
        provider, external_id = account
        conn = self._get_connection()
        row = conn.execute(
            "SELECT person_id FROM person_accounts WHERE provider = ? AND external_id = ?",
            (provider, external_id),
        ).fetchone()
        if row is not None:
            return row[0]
        row = conn.execute(
            "SELECT person_id FROM person_accounts WHERE external_id = ? LIMIT 1",
            (external_id,),
        ).fetchone()
        return row[0] if row is not None else None

    @staticmethod
    def _name_label(intro) -> str:
        """Имя из самопредставления — ТОЛЬКО имя-кандидат, без содержимого.

        Фолбэк «первые слова» замерен как утечка: тестовые маркеры и текст
        сообщений попадали в карточки ЗНАКОМЫЕ (2026-11-29).
        """
        if not intro:
            return "незнакомец"
        words = re.findall(r"[А-ЯЁ][а-яё]{3,}", str(intro)) or re.findall(
            r"\b[A-Z][a-z]{3,}\b", str(intro)
        )
        return words[0] if words else "незнакомец"

    def known_people(self, exclude_session_id: Optional[str], limit: int = 5) -> List[Dict]:
        """Карточки «кто есть кто»: ДРУГИЕ люди, только имя и дата, без содержимого.

        Фаза 2 (docs/memory-identity.md): Кристина знает, что Иван существует
        третьим лицом, но не тянет его реплики и темы в чужой диалог.
        """
        conn = self._get_connection()
        my_person = self._lookup_person_id(parse_account(exclude_session_id))
        rows = conn.execute(
            """SELECT pa.person_id, MIN(pa.external_id) AS external_id,
                      (SELECT m.content FROM messages m
                         JOIN session_persons sp ON sp.session_id = m.session_id
                        WHERE sp.person_id = pa.person_id AND m.role = 'user'
                        ORDER BY m.id ASC LIMIT 1) AS intro,
                      (SELECT MIN(m.timestamp) FROM messages m
                         JOIN session_persons sp ON sp.session_id = m.session_id
                        WHERE sp.person_id = pa.person_id) AS first_seen
               FROM person_accounts pa
              WHERE pa.person_id != COALESCE(?, -1)
              GROUP BY pa.person_id
              ORDER BY first_seen DESC LIMIT ?""",
            (my_person, limit),
        ).fetchall()
        return [
            {"person_id": r[0], "external_id": r[1],
             "label": self._name_label(r[2]), "first_seen": (r[3] or "")[:10]}
            for r in rows
        ]

    def link_accounts(self, session_id: str, target_external_id: str,
                      confirmed: bool = False) -> Dict:
        """Ручная линковка аккаунтов одного человека (Фаза 2).

        Только явное действие пользователя: без confirmed=True — предпросмотр
        без изменений. Автослияние разных людей запрещено (docs/memory-identity.md).
        """
        account = parse_account(session_id)
        source = self._lookup_person_id(account)
        if source is None:
            return {"status": "unknown_identity"}
        conn = self._get_connection()
        target = conn.execute(
            "SELECT person_id FROM person_accounts WHERE external_id = ? LIMIT 1",
            (str(target_external_id),),
        ).fetchone()
        if target is None:
            return {"status": "target_not_found"}
        if target[0] == source:
            return {"status": "already_linked", "person_id": source}
        if not confirmed:
            return {"status": "preview", "source_person_id": source,
                    "target_person_id": target[0]}
        with conn:
            conn.execute("UPDATE person_accounts SET person_id = ? WHERE person_id = ?",
                         (source, target[0]))
            conn.execute("UPDATE session_persons SET person_id = ? WHERE person_id = ?",
                         (source, target[0]))
            conn.execute("DELETE FROM persons WHERE person_id = ?", (target[0],))
            self._log_person_op(conn, source, "link")
        return {"status": "linked", "person_id": source, "merged_person_id": target[0]}

    def _purge_matching(self, conn, table: str, values: List[str]) -> int:
        """DELETE по session_id/user_id/chat_id строго по белому списку таблиц."""
        if table not in _PURGEABLE_PERSON_TABLES:
            raise ValueError(f"Table {table!r} is not allowed in _purge_matching")
        if not values:
            return 0
        marks = ",".join("?" for _ in values)
        for allowed_table in _PURGEABLE_PERSON_TABLES:
            if allowed_table != table:
                continue
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({allowed_table})")]
            deleted = 0
            for key in ("session_id", "user_id", "chat_id"):
                if key in cols:
                    # CAST(... AS TEXT): смешанные session/user/chat значения в одном
                    # списке; SQLite сравнивает нестрого, PG бросает bigint-ошибку
                    deleted += conn.execute(
                        f"DELETE FROM {allowed_table} WHERE CAST({key} AS TEXT) IN ({marks})",
                        tuple(values),
                    ).rowcount
            return deleted
        return 0

    def forget_person(self, session_id: str, confirmed: bool = False) -> Dict:
        """«Забудь меня»: полное удаление данных человека (Фаза 3).

        Сообщения, интересы, диалоговое состояние, намерения, проактив,
        учётные записи и сам person. Без confirmed=True — предпросмотр.
        """
        account = parse_account(session_id)
        person_id = self._lookup_person_id(account)
        if person_id is None:
            return {"status": "unknown_identity"}
        conn = self._get_connection()
        ext_ids = [r[0] for r in conn.execute(
            "SELECT external_id FROM person_accounts WHERE person_id = ?", (person_id,))]
        sessions = [r[0] for r in conn.execute(
            "SELECT session_id FROM session_persons WHERE person_id = ?", (person_id,))]
        chat_ids = []
        for s in sessions:
            try:
                parts = json.loads(s)
                if isinstance(parts, list) and len(parts) >= 2:
                    chat_ids.append(str(parts[1]))
            except (ValueError, TypeError):
                pass
        values = list(dict.fromkeys(ext_ids + sessions + chat_ids))
        if not confirmed:
            return {"status": "preview", "person_id": person_id,
                    "accounts": ext_ids, "sessions": len(sessions)}
        deleted = {}
        with conn:
            # Stage C2: все таблицы с данными персоны, включая архив и
            # проактивную историю; person_op_log НЕ трогаем — остаётся только
            # обезличенная запись op='forgetme' с числовым person_id.
            for table in _PURGEABLE_PERSON_TABLES:
                deleted[table] = self._purge_matching(conn, table, values)
            deleted["session_persons"] = conn.execute(
                "DELETE FROM session_persons WHERE person_id = ?", (person_id,)).rowcount
            deleted["person_accounts"] = conn.execute(
                "DELETE FROM person_accounts WHERE person_id = ?", (person_id,)).rowcount
            deleted["persons"] = conn.execute(
                "DELETE FROM persons WHERE person_id = ?", (person_id,)).rowcount
            deleted["person_semantic_digest"] = conn.execute(
                "DELETE FROM person_semantic_digest WHERE person_id = ?", (person_id,)).rowcount
            self._log_person_op(conn, person_id, "forgetme")
        return {"status": "forgotten", "person_id": person_id, "deleted": deleted}

    def purge_older_than(self, days: int) -> Dict:
        """TTL: устаревшие сообщения АРХИВИРУЮТСЯ в messages_archive (Фаза 3).

        Одна транзакция: INSERT ... SELECT ... ON CONFLICT DO NOTHING в архив,
        затем DELETE из messages. В person_op_log пишется ровно одна запись
        op='ttl_compact' (person_id=0 — системная операция) строго тогда,
        когда реально перемещено > 0 строк.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        conn = self._get_connection()
        with conn:
            moved = conn.execute(
                "INSERT INTO messages_archive"
                " (id, session_id, role, content, speaker, channel, timestamp, created_at)"
                " SELECT id, session_id, role, content, speaker, channel, timestamp, created_at"
                " FROM messages WHERE timestamp < ?"
                " ON CONFLICT (id) DO NOTHING",
                (cutoff,),
            ).rowcount
            n_msg = conn.execute(
                "DELETE FROM messages WHERE timestamp < ?", (cutoff,)).rowcount
            n_int = conn.execute(
                "DELETE FROM cognitive_interests WHERE updated_at < ?", (cutoff,)).rowcount
            if moved > 0:
                self._log_person_op(conn, 0, "ttl_compact")
        return {"cutoff": cutoff, "archived": moved, "messages": n_msg,
                "interests": n_int}

    # ── C2 (режим 1): TTL-дистилляция в person_semantic_digest ──────────

    def get_person_digest(self, person_id: int) -> str:
        """Выжимка стабильных фактов и границ общения; '' — если ещё нет."""
        conn = self._get_connection()
        row = conn.execute(
            "SELECT digest FROM person_semantic_digest WHERE person_id = ?",
            (person_id,),
        ).fetchone()
        return str(row[0]) if row else ""

    def person_digest(self, session_id: str) -> str:
        """Выжимка памяти по сессии (пустая строка — если person не найден)."""
        account = parse_account(session_id)
        if account is None:
            return ""
        person_id = self._lookup_person_id(account)
        return self.get_person_digest(person_id) if person_id is not None else ""

    def update_person_digest(self, person_id: int, digest: str) -> None:
        """Пишет выжимку (durable ДО стирания сырья — I1)."""
        conn = self._get_connection()
        now = datetime.now(timezone.utc).isoformat()
        with conn:
            conn.execute(
                "INSERT INTO person_semantic_digest (person_id, digest, updated_at)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(person_id) DO UPDATE SET digest = excluded.digest,"
                " updated_at = excluded.updated_at",
                (person_id, digest, now),
            )

    def expired_raw_by_person(self, days: int) -> Dict[int, Dict]:
        """Сырьё старше TTL по person из messages и messages_archive.

        Сессии без person-маппинга не возвращаются — их сырьё остаётся
        нетронутым (безопасное умолчание, карта непроверенного спеки).
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        conn = self._get_connection()
        session_person = {
            str(r[0]): int(r[1])
            for r in conn.execute("SELECT session_id, person_id FROM session_persons").fetchall()
        }
        batches: Dict[int, Dict] = {}
        for table in ("messages", "messages_archive"):
            rows = conn.execute(
                f"SELECT session_id, timestamp, role, content FROM {table} WHERE timestamp < ?",
                (cutoff,),
            ).fetchall()
            for row in rows:
                # Позиционный доступ: строки PG-фасада dict-подобные,
                # распаковка кортежа даёт КЛЮЧИ, а не значения (замерено
                # на проде 2026-12-13).
                sid, ts, role, content = row[0], row[1], row[2], row[3]
                person_id = session_person.get(str(sid))
                if person_id is None:
                    continue
                batch = batches.setdefault(person_id, {
                    "cutoff": cutoff,
                    "sessions": set(),
                    "entries": [],
                    "old_digest": self.get_person_digest(person_id),
                })
                batch["sessions"].add(str(sid))
                batch["entries"].append((str(ts or ""), str(role or ""), str(content or "")))
        for batch in batches.values():
            batch["sessions"] = sorted(batch["sessions"])
            batch["entries"].sort()
        return batches

    def erase_expired_raw(self, person_id: int, sessions: Sequence[str], cutoff: str) -> int:
        """Физически стирает сырые логи старше cutoff по сессиям person.

        Вызывается строго ПОСЛЕ записи выжимки (I1). Возвращает число
        стёртых строк из messages и messages_archive.
        """
        if not sessions:
            return 0
        marks = ",".join("?" * len(sessions))
        conn = self._get_connection()
        deleted = 0
        with conn:
            for table in ("messages", "messages_archive"):
                deleted += conn.execute(
                    f"DELETE FROM {table} WHERE timestamp < ? AND session_id IN ({marks})",
                    (cutoff, *sessions),
                ).rowcount
        return deleted

    def log_person_op(self, person_id: int, op: str) -> None:
        """Обезличенная запись операции (Zero-PII: числовой id + op + time)."""
        conn = self._get_connection()
        with conn:
            self._log_person_op(conn, person_id, op)

    def save_message(self, session_id: str, role: str, content: str, 
                     speaker: str = None, channel: str = 'unknown'):
        """Сохранить сообщение"""
        conn = self._get_connection()
        cursor = conn.cursor()
        
        cursor.execute(
            """INSERT INTO messages (session_id, role, content, speaker, channel, timestamp)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (session_id, role, content, speaker, channel, datetime.now().isoformat())
        )
        self.resolve_person_id(session_id, conn=conn)
        conn.commit()
    
    def get_recent_messages(self, session_id: str, limit: int = 10) -> List[Dict]:
        """Получить последние сообщения сессии"""
        conn = self._get_connection()
        cursor = conn.cursor()
        
        cursor.execute(
            """SELECT role, content, speaker, timestamp 
               FROM messages 
               WHERE session_id = ? 
               ORDER BY id DESC
               LIMIT ?""",
            (session_id, limit)
        )
        
        rows = cursor.fetchall()
        return [dict(row) for row in reversed(rows)]

    def save_exchange(self, session_id: str, user_input: str, response: str,
                      channel: str = 'unknown', appraisal=None, event_id=None,
                      expected_revision=None, now=None, speaker=None):
        """Commit turn, dialogue receipt and source-linked interest atomically.

        Stable transport event IDs replay committed replies without new writes.
        The caller should also check get_exchange before invoking a model.
        """
        from dialogue_state import _get_exchange, _now, apply_exchange
        conn = self._get_connection()
        now = _now(now)
        timestamp = now.isoformat()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = _get_exchange(conn, session_id, event_id, user_input)
            if previous is not None:
                return previous
            self.resolve_person_id(session_id, conn=conn)
            # C1: любое входящее/исходящее сообщение в любом аккаунте обновляет
            # персональные last_interaction_at / last_active_account_id (контракт п. 3).
            self.record_person_interaction(session_id, conn=conn)
            if appraisal is not None:
                from dataclasses import asdict
                from cognitive_appraisal import Appraisal
                if not isinstance(appraisal, Appraisal):
                    raise ValueError("Interest update requires a validated appraisal")
                Appraisal.parse(json.dumps(asdict(appraisal), ensure_ascii=False), user_input)
            user_row = conn.execute(
                """INSERT INTO messages (session_id, role, content, channel, timestamp)
                   VALUES (?, 'user', ?, ?, ?) RETURNING id""",
                (session_id, user_input, channel, timestamp),
            )
            user_message_id = user_row.fetchone()[0]
            assistant_row = conn.execute(
                """INSERT INTO messages (session_id, role, content, channel, timestamp, speaker)
                   VALUES (?, 'assistant', ?, ?, ?, ?) RETURNING id""",
                (session_id, response, channel, timestamp, speaker),
            )
            assistant_message_id = assistant_row.fetchone()[0]
            receipt = apply_exchange(
                conn, session_id, user_input, response, user_message_id,
                assistant_message_id,
                update=getattr(appraisal, "dialogue", None), event_id=event_id,
                expected_revision=expected_revision, now=now,
            )
            receipt["agent_name"] = speaker or "Kristina"
            if appraisal is not None and appraisal.interest_action in ("clear", "replace"):
                conn.execute("""UPDATE agent_intentions SET status='cancelled', reason='source_changed',
                    updated_at=? WHERE session_id=? AND status IN ('planning','planned','running')""",
                    (datetime.now(timezone.utc).isoformat(), session_id))
            if appraisal is not None and appraisal.interest_action == "clear":
                conn.execute("DELETE FROM cognitive_interests WHERE session_id = ?", (session_id,))
            elif appraisal is not None and appraisal.interest_action == "replace":
                conn.execute(
                    """INSERT INTO cognitive_interests
                       (session_id, topic, reflection, source_quote, source_message_id, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT (session_id) DO UPDATE SET
                           topic = excluded.topic, reflection = excluded.reflection,
                           source_quote = excluded.source_quote,
                           source_message_id = excluded.source_message_id,
                           updated_at = excluded.updated_at""",
                    (session_id, appraisal.topic, appraisal.reflection, appraisal.source_quote,
                     user_message_id, datetime.now(timezone.utc).isoformat()),
                )
            return receipt

    def get_exchange(self, session_id, event_id, user_input):
        from dialogue_state import DialogueStore
        return DialogueStore(self).get_exchange(session_id, event_id, user_input)

    def get_interest(self, session_id: str) -> Optional[Dict]:
        """One interpretation per conversation, anchored to an actual user message."""
        row = self._get_connection().execute(
            """SELECT i.topic, i.reflection, i.source_quote, i.updated_at,
                      i.source_message_id, 'user_report' AS source_kind
               FROM cognitive_interests i JOIN messages m ON m.id = i.source_message_id
               WHERE i.session_id = ? AND m.session_id = i.session_id AND m.role = 'user'""",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_session_history(self, session_id: str) -> List[Dict]:
        """Получить всю историю сессии"""
        conn = self._get_connection()
        cursor = conn.cursor()
        
        cursor.execute(
            """SELECT role, content, speaker, timestamp, channel 
               FROM messages 
               WHERE session_id = ? 
               ORDER BY timestamp ASC""",
            (session_id,)
        )
        
        rows = cursor.fetchall()
        return [dict(row) for row in rows]
    
    def get_context_for_llm(self, session_id: str, limit: int = 5) -> List[Dict]:
        """Получить контекст для LLM"""
        messages = self.get_recent_messages(session_id, limit)
        return [{"role": m["role"], "content": m["content"]} for m in messages]
    
    def get_all_sessions(self) -> List[str]:
        """Получить список всех сессий"""
        conn = self._get_connection()
        cursor = conn.cursor()
        
        cursor.execute("SELECT DISTINCT session_id FROM messages ORDER BY timestamp DESC")
        rows = cursor.fetchall()
        return [row[0] for row in rows]
    
    def get_stats(self) -> Dict:
        """Статистика базы данных"""
        conn = self._get_connection()
        cursor = conn.cursor()
        
        cursor.execute("SELECT COUNT(*) FROM messages")
        total_messages = cursor.fetchone()[0]
        
        cursor.execute("SELECT COUNT(DISTINCT session_id) FROM messages")
        total_sessions = cursor.fetchone()[0]
        
        return {
            "total_messages": total_messages,
            "total_sessions": total_sessions
        }
    
    def get_messages(self, session_id: str, limit: int = 10) -> List[tuple]:
        """Последние сообщения сессии как кортежи (role, content)"""
        messages = self.get_recent_messages(session_id, limit)
        return [(m["role"], m["content"]) for m in messages]

    def get_shared_context(self, exclude_session_id: Optional[str],
                           message_limit: int = 12,
                           interest_limit: int = 5,
                           chat_limit: int = 4,
                           anchor_limit: int = 2) -> Dict:
        """Cross-chat memory of the SAME person: their other conversations.

        One person, one memory — scoped to person identity (measured
        2026-11-29: two different telegram accounts shared one memory block
        and their names/topics merged — the «Крис/Иван» incident). Only
        sessions whose account maps to the same person enter; other people
        are reachable ONLY via search_cross_chat_speakers (СПРАВКА ПАМЯТИ).
        Each included chat also contributes its FIRST exchange as a pinned
        anchor — that is where people introduce themselves, and the name
        must survive the sliding recent window (measured 2026-11-26).
        Anonymous callers and unparseable identities get nothing.
        """
        if not exclude_session_id:
            return {"messages": [], "interests": []}
        conn = self._get_connection()
        person_id = self.resolve_person_id(exclude_session_id)
        if person_id is None:
            return {"messages": [], "interests": []}
        sessions = [row[0] for row in conn.execute(
            """SELECT m.session_id FROM messages m
               JOIN session_persons sp ON sp.session_id = m.session_id
               WHERE m.session_id != ? AND sp.person_id = ?
               GROUP BY m.session_id ORDER BY MAX(m.id) DESC LIMIT ?""",
            (exclude_session_id, person_id, chat_limit),
        ).fetchall()]
        by_id = {}
        for session in sessions:
            for row in conn.execute(
                """SELECT id, session_id, role, content, timestamp FROM messages
                   WHERE session_id = ? ORDER BY id ASC LIMIT ?""",
                (session, anchor_limit),
            ).fetchall():
                item = dict(row)
                item["anchor"] = True
                by_id[row[0]] = item
        for row in conn.execute(
            """SELECT m.id, m.session_id, m.role, m.content, m.timestamp
               FROM messages m
               JOIN session_persons sp ON sp.session_id = m.session_id
               WHERE m.session_id != ? AND sp.person_id = ?
               ORDER BY m.id DESC LIMIT ?""",
            (exclude_session_id, person_id, message_limit),
        ).fetchall():
            item = dict(row)
            item["anchor"] = by_id.get(row[0], {}).get("anchor", False)
            by_id[row[0]] = item
        messages = [by_id[key] for key in sorted(by_id)]
        irows = conn.execute(
            """SELECT ci.session_id, ci.topic, ci.reflection, ci.updated_at
               FROM cognitive_interests ci
               JOIN session_persons sp ON sp.session_id = ci.session_id
               WHERE ci.session_id != ? AND sp.person_id = ?
               ORDER BY ci.updated_at DESC LIMIT ?""",
            (exclude_session_id, person_id, interest_limit),
        ).fetchall()
        return {"messages": messages, "interests": [dict(row) for row in irows]}

    def search_cross_chat_speakers(self, name: str, exclude_session_id: Optional[str],
                                   limit: int = 4) -> List[Dict]:
        """Message records from OTHER chats mentioning `name` — identity evidence
        for deterministic «тебе X писал?» lookups (bounded).

        Russian inflection-safe: ё/е is normalized and the search matches the
        full word OR its 4-char stem («Иваном» finds «Иван из Томска»).
        """
        if not exclude_session_id or not name:
            return []
        norm = name.replace("ё", "е").replace("Ё", "Е")
        expr = "REPLACE(REPLACE(content,'ё','е'),'Ё','Е')"
        patterns = [f"%{norm}%"]
        if len(norm) > 4:
            patterns.append(f"%{norm[:4]}%")
        clauses = " OR ".join(f"{expr} LIKE ?" for _ in patterns)
        rows = self._get_connection().execute(
            f"""SELECT session_id, role, content, timestamp FROM messages
                WHERE session_id != ? AND session_id LIKE '[%' AND ({clauses})
                ORDER BY id DESC LIMIT ?""",
            (exclude_session_id, *patterns, limit),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def search_messages(self, keyword: str) -> List[Dict]:
        """Поиск по тексту среди всех сессий"""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT session_id, role, content, timestamp FROM messages
               WHERE role LIKE ? OR content LIKE ?
               ORDER BY timestamp DESC""",
            (f"%{keyword}%", f"%{keyword}%")
        )
        rows = cursor.fetchall()
        return [dict(row) for row in rows]

    def clear_user(self, session_id: str) -> None:
        """Удалить все сообщения сессии"""
        conn = self._get_connection()
        with conn:
            from dialogue_state import clear_session
            clear_session(conn, session_id)
            conn.execute("DELETE FROM agent_intentions WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM cognitive_interests WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))

    def close(self):
        """Закрыть соединение"""
        if self._pg is not None:
            if hasattr(self._local, 'pg_connection'):
                self._local.pg_connection.close()
                del self._local.pg_connection
            self._pg.close()
            return
        if hasattr(self._local, 'connection'):
            self._local.connection.close()
            del self._local.connection


# Глобальный инстанс
_memory_instance = None

def get_memory() -> PersistentMemory:
    """Получить глобальный инстанс PersistentMemory"""
    global _memory_instance
    if _memory_instance is None:
        _memory_instance = PersistentMemory()
    return _memory_instance
