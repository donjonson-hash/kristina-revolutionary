import sqlite3
import json
from datetime import datetime, timezone
from typing import List, Dict, Optional
import threading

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

class PersistentMemory:
    """SQLite-хранилище диалогов (синхронная версия)"""
    
    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._local = threading.local()
        self._init_db()
    
    def _get_connection(self):
        """Получить соединение с БД (потокобезопасно)"""
        if not hasattr(self._local, 'connection'):
            self._local.connection = sqlite3.connect(self.db_path, check_same_thread=False)
            self._local.connection.row_factory = sqlite3.Row
        return self._local.connection
    
    def _init_db(self):
        """Инициализация базы данных"""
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
        self._migrate_identity(conn)
        
        from intention_cycle import init_tables
        init_tables(conn)
        from dialogue_state import init_tables as init_dialogue_tables
        init_dialogue_tables(conn)
        from telegram_runtime import init_tables as init_telegram_tables
        init_telegram_tables(conn)
        conn.commit()
        conn.close()
        print(f"✅ База данных готова: {self.db_path}")
    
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
                    "INSERT INTO persons (created_at) VALUES (?)",
                    (datetime.now(timezone.utc).isoformat(),),
                )
                person_id = created.lastrowid
            own.execute(
                "INSERT OR IGNORE INTO person_accounts"
                " (provider, external_id, person_id, created_at) VALUES (?, ?, ?, ?)",
                (provider, external_id, person_id, datetime.now(timezone.utc).isoformat()),
            )
        own.execute(
            "INSERT OR IGNORE INTO session_persons (session_id, person_id) VALUES (?, ?)",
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
            if appraisal is not None:
                from dataclasses import asdict
                from cognitive_appraisal import Appraisal
                if not isinstance(appraisal, Appraisal):
                    raise ValueError("Interest update requires a validated appraisal")
                Appraisal.parse(json.dumps(asdict(appraisal), ensure_ascii=False), user_input)
            user_row = conn.execute(
                """INSERT INTO messages (session_id, role, content, channel, timestamp)
                   VALUES (?, 'user', ?, ?, ?)""",
                (session_id, user_input, channel, timestamp),
            )
            assistant_row = conn.execute(
                """INSERT INTO messages (session_id, role, content, channel, timestamp, speaker)
                   VALUES (?, 'assistant', ?, ?, ?, ?)""",
                (session_id, response, channel, timestamp, speaker),
            )
            receipt = apply_exchange(
                conn, session_id, user_input, response, user_row.lastrowid,
                assistant_row.lastrowid,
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
                    """INSERT OR REPLACE INTO cognitive_interests
                       (session_id, topic, reflection, source_quote, source_message_id, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (session_id, appraisal.topic, appraisal.reflection, appraisal.source_quote,
                     user_row.lastrowid, datetime.now(timezone.utc).isoformat()),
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
