"""
User Profile Database Layer — connects app1 chatbot to the main MySQL user system.
Manages: skills, work experience, education, completed courses, and profile summary.
"""
from flask import current_app
import MySQLdb.cursors
from db_compat import refresh_flask_mysql_connection


# ── Table Creation (run once) ──

# Extracted so the wrong-schema migration path below can re-create exactly this
# table by name. (It used to reference `_TABLES_SQL[-1]`, which silently pointed
# at whatever happened to be last in the list — a latent bug that grows every
# time a new table is appended.)
_USER_CONVERSATIONS_SQL = """CREATE TABLE IF NOT EXISTS user_conversations (
        username VARCHAR(255) PRIMARY KEY,
        session_id VARCHAR(100) NOT NULL,
        mode VARCHAR(32) DEFAULT 'chat',
        messages LONGTEXT,
        summary TEXT DEFAULT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
    )"""

_TABLES_SQL = [
    """CREATE TABLE IF NOT EXISTS user_skills (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        skill_name VARCHAR(255) NOT NULL,
        skill_level ENUM('begynder','mellem','avanceret','ekspert') DEFAULT 'mellem',
        numeric_level INT DEFAULT NULL,
        category VARCHAR(60) DEFAULT NULL,
        source VARCHAR(50) DEFAULT 'manual',
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY unique_skill (username, skill_name),
        INDEX idx_username (username)
    )""",
    """CREATE TABLE IF NOT EXISTS user_experience (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        title VARCHAR(255) NOT NULL,
        company VARCHAR(255) DEFAULT '',
        start_year INT DEFAULT NULL,
        end_year INT DEFAULT NULL,
        is_current TINYINT(1) DEFAULT 0,
        description TEXT DEFAULT NULL,
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_username (username)
    )""",
    """CREATE TABLE IF NOT EXISTS user_education (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        degree VARCHAR(255) NOT NULL,
        institution VARCHAR(255) DEFAULT '',
        year_completed INT DEFAULT NULL,
        description TEXT DEFAULT NULL,
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_username (username)
    )""",
    """CREATE TABLE IF NOT EXISTS user_completed_courses (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        course_title VARCHAR(255) NOT NULL,
        course_handle VARCHAR(255) DEFAULT NULL,
        vendor VARCHAR(255) DEFAULT '',
        completed_date VARCHAR(50) DEFAULT NULL,
        certificate_note TEXT DEFAULT NULL,
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY unique_course (username, course_title),
        INDEX idx_username (username)
    )""",
    """CREATE TABLE IF NOT EXISTS user_profile_summary (
        username VARCHAR(255) PRIMARY KEY,
        headline VARCHAR(500) DEFAULT '',
        bio TEXT DEFAULT NULL,
        goals TEXT DEFAULT NULL,
        target_role VARCHAR(255) DEFAULT '',
        preferred_location VARCHAR(255) DEFAULT '',
        preferred_format VARCHAR(100) DEFAULT '',
        budget_range VARCHAR(100) DEFAULT '',
        cv_prefs TEXT DEFAULT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
    )""",
    # Persisted, AI-built learning paths (suggest_learning_path / save_learning_path).
    # `steps` is a JSON array of {order, level, topic, reason, courses:[{handle,
    # title, ...}], cost, duration_days}. Survives the chat session so a finished
    # profile turns into durable, trackable value (shown on the profile page).
    """CREATE TABLE IF NOT EXISTS user_learning_paths (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        title VARCHAR(255) NOT NULL,
        goal VARCHAR(500) DEFAULT '',
        steps LONGTEXT,
        total_cost INT DEFAULT NULL,
        total_duration_days INT DEFAULT NULL,
        source VARCHAR(40) DEFAULT 'ai',
        status ENUM('aktiv','fuldfoert','arkiveret') DEFAULT 'aktiv',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        INDEX idx_username (username, updated_at DESC)
    ) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    _USER_CONVERSATIONS_SQL,
    """CREATE TABLE IF NOT EXISTS conversation_history (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        session_id VARCHAR(100) NOT NULL,
        title VARCHAR(255) DEFAULT 'Ny samtale',
        mode VARCHAR(20) NOT NULL DEFAULT 'chat',
        messages LONGTEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        INDEX idx_user_updated (username, updated_at DESC)
    )""",
    """CREATE TABLE IF NOT EXISTS user_learning_goals (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        title VARCHAR(255) NOT NULL,
        description TEXT DEFAULT NULL,
        target_date VARCHAR(50) DEFAULT NULL,
        status ENUM('aktiv','fuldfoert','paa_pause') DEFAULT 'aktiv',
        shared_with_hr TINYINT(1) NOT NULL DEFAULT 0,
        shared_company_id INT DEFAULT NULL,
        shared_at DATETIME DEFAULT NULL,
        company_id INT DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        INDEX idx_username (username)
    )""",
    # Weekly heartbeat queue (profile_checkins.py): things the assistant may take up
    # the next time this person opens it. Own rows only; erased with the profile.
    """CREATE TABLE IF NOT EXISTS user_profile_checkins (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        kind VARCHAR(30) NOT NULL,
        ref VARCHAR(120) NOT NULL DEFAULT '',
        topic VARCHAR(255) NOT NULL,
        reason VARCHAR(500) DEFAULT NULL,
        status ENUM('pending','asked','answered','dismissed') NOT NULL DEFAULT 'pending',
        ask_count INT NOT NULL DEFAULT 0,
        asked_at TIMESTAMP NULL DEFAULT NULL,
        resolved_at TIMESTAMP NULL DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_user_kind_ref (username, kind, ref),
        INDEX idx_user_status (username, status)
    )""",
    """CREATE TABLE IF NOT EXISTS user_certifications (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        name VARCHAR(255) NOT NULL,
        issuer VARCHAR(255) DEFAULT '',
        issue_date VARCHAR(20) DEFAULT NULL,
        expiry_date VARCHAR(20) DEFAULT NULL,
        credential_id VARCHAR(255) DEFAULT NULL,
        credential_url VARCHAR(500) DEFAULT NULL,
        source VARCHAR(50) DEFAULT 'manual',
        expiry_reminded_for VARCHAR(20) DEFAULT NULL,
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_username (username)
    )""",
    """CREATE TABLE IF NOT EXISTS user_languages (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        language VARCHAR(100) NOT NULL,
        proficiency ENUM('begynder','mellem','flydende','modersmaal') DEFAULT 'mellem',
        source VARCHAR(50) DEFAULT 'manual',
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY unique_language (username, language),
        INDEX idx_username (username)
    )""",
    """CREATE TABLE IF NOT EXISTS user_portfolio_links (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        label VARCHAR(150) NOT NULL,
        url VARCHAR(500) NOT NULL,
        kind VARCHAR(40) DEFAULT 'link',
        source VARCHAR(50) DEFAULT 'manual',
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_username (username)
    )""",
    # Atomic, free-form facts the AI learns about the user (preferences, life
    # context, personality, interests) — distinct from the structured profile
    # sections above. Powers the Mind-Map and the "what I know about you" context
    # injected into every chat turn. `used_count`/`last_used_at` track when a
    # memory actually informs a conversation so the UI can surface it in realtime.
    """CREATE TABLE IF NOT EXISTS user_memories (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        category VARCHAR(60) NOT NULL DEFAULT 'andet',
        label VARCHAR(200) NOT NULL,
        detail TEXT DEFAULT NULL,
        source VARCHAR(40) DEFAULT 'ai',
        confidence FLOAT DEFAULT 0.8,
        used_count INT DEFAULT 0,
        last_used_at DATETIME DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY unique_memory (username, label),
        INDEX idx_username (username),
        INDEX idx_cat (username, category)
    ) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    # Which conversation is "open" per surface. Replaces the single-row-per-user
    # user_conversations as the resume pointer, so the chat and the profiler can
    # never overwrite each other and a fresh session never falls back to an old
    # transcript. `mode` uses the sidebar vocabulary (chat | profiler).
    """CREATE TABLE IF NOT EXISTS user_active_sessions (
        username VARCHAR(255) NOT NULL,
        mode VARCHAR(20) NOT NULL,
        session_id VARCHAR(100) NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (username, mode)
    ) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    # Durable cross-session memory per surface. Lives apart from any transcript,
    # so starting a new chat can never erase what earlier sessions taught the AI.
    """CREATE TABLE IF NOT EXISTS user_conversation_summaries (
        username VARCHAR(255) NOT NULL,
        mode VARCHAR(20) NOT NULL,
        summary TEXT DEFAULT NULL,
        source_session_id VARCHAR(100) DEFAULT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (username, mode)
    ) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    # Semantic index over what the AI knows about the user: memories, structured
    # profile facts and conversation digests (app1/user_knowledge.py). The
    # embedding is a normalised float32 blob; rows without one still serve the
    # keyword fallback.
    """CREATE TABLE IF NOT EXISTS user_knowledge (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL,
        source_type VARCHAR(32) NOT NULL,
        source_id VARCHAR(64) NOT NULL,
        mode VARCHAR(20) DEFAULT NULL,
        content TEXT NOT NULL,
        content_hash CHAR(40) NOT NULL,
        embedding MEDIUMBLOB DEFAULT NULL,
        embedding_model VARCHAR(64) DEFAULT NULL,
        dims SMALLINT DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uk_source (username, source_type, source_id),
        INDEX idx_user_type (username, source_type, updated_at)
    ) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
]


def _column_exists(cur, table, column):
    cur.execute(
        "SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = %s AND COLUMN_NAME = %s LIMIT 1",
        (table, column),
    )
    return cur.fetchone() is not None


def _index_exists(cur, table, index_name):
    cur.execute(
        "SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = %s AND INDEX_NAME = %s LIMIT 1",
        (table, index_name),
    )
    return cur.fetchone() is not None


def _ensure_column(cur, table, column, ddl):
    """Add a column only when information_schema says it is missing.

    Checking the catalog (instead of probing with SELECT and treating ANY error
    as "missing") means a lock timeout or dropped connection can never trigger a
    schema change."""
    try:
        if _column_exists(cur, table, column):
            return
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
        current_app.mysql.connection.commit()
    except Exception as err:
        print(f"[UserProfileDB] {table}.{column} migration skipped: {err}")
        try:
            current_app.mysql.connection.rollback()
        except Exception:
            pass


def _ensure_index(cur, table, index_name, columns_sql):
    try:
        if _index_exists(cur, table, index_name):
            return
        cur.execute(f"ALTER TABLE {table} ADD INDEX {index_name} ({columns_sql})")
        current_app.mysql.connection.commit()
    except Exception as err:
        print(f"[UserProfileDB] index {table}.{index_name} skipped: {err}")
        try:
            current_app.mysql.connection.rollback()
        except Exception:
            pass


_MODE_SQL = "CASE WHEN LOWER(COALESCE(mode, '')) IN ('profiler', 'profile') THEN 'profiler' ELSE 'chat' END"


def _backfill_conversation_state(cur):
    """One-way copy of the legacy single-row user_conversations into the per-mode
    pointer + durable summary tables. INSERT IGNORE keeps it idempotent and never
    overwrites state written by the new code."""
    try:
        cur.execute(
            "INSERT IGNORE INTO user_active_sessions (username, mode, session_id) "
            f"SELECT username, {_MODE_SQL}, session_id FROM user_conversations "
            "WHERE session_id IS NOT NULL AND session_id <> ''"
        )
        cur.execute(
            "INSERT IGNORE INTO user_conversation_summaries (username, mode, summary, source_session_id) "
            f"SELECT username, {_MODE_SQL}, summary, session_id FROM user_conversations "
            "WHERE summary IS NOT NULL AND summary <> ''"
        )
        current_app.mysql.connection.commit()
    except Exception as err:
        print(f"[UserProfileDB] conversation state backfill skipped: {err}")
        try:
            current_app.mysql.connection.rollback()
        except Exception:
            pass


_tables_ensured = False
# True once ensure_tables has seen user_learning_goals.company_id.
_goal_company_column = False


def ensure_tables():
    """Create tables if they don't exist. Cached after first success (Phase 2C)."""
    global _tables_ensured, _goal_company_column
    # Always verify/heal the request connection FIRST, even when the table
    # creation is cached. flask_mysqldb hands back the same connection object for
    # the whole request even if its socket died mid-request, so callers (profile
    # load + every profile tool executor) rely on this to recover a dead
    # connection rather than failing with InterfaceError(0, '').
    try:
        refresh_flask_mysql_connection(current_app.mysql)
    except Exception:
        pass
    if _tables_ensured:
        return
    try:
        cur = current_app.mysql.connection.cursor()
        for i, sql in enumerate(_TABLES_SQL):
            try:
                cur.execute(sql)
            except Exception as table_err:
                print(f"[UserProfileDB] Table {i} creation error: {table_err}")
                current_app.mysql.connection.rollback()
        current_app.mysql.connection.commit()

        # Idempotent migration: add the cross-session rolling `summary` column to
        # an existing user_conversations table (mirrors the anonymous-profile
        # conversation_summary). Safe to run every boot — a duplicate-column error
        # just rolls back and is ignored.
        try:
            cur.execute("SELECT summary FROM user_conversations LIMIT 0")
        except Exception:
            current_app.mysql.connection.rollback()
            try:
                cur.execute("ALTER TABLE user_conversations ADD COLUMN summary TEXT DEFAULT NULL")
                current_app.mysql.connection.commit()
            except Exception as alter_err:
                print(f"[UserProfileDB] summary column migration skipped: {alter_err}")
                try:
                    current_app.mysql.connection.rollback()
                except Exception:
                    pass

        # Idempotent migration: add mode column to user_conversations
        try:
            cur.execute("SELECT mode FROM user_conversations LIMIT 0")
        except Exception:
            current_app.mysql.connection.rollback()
            try:
                cur.execute("ALTER TABLE user_conversations ADD COLUMN mode VARCHAR(32) DEFAULT 'chat'")
                current_app.mysql.connection.commit()
            except Exception as alter_err:
                print(f"[UserProfileDB] mode column migration skipped: {alter_err}")
                try:
                    current_app.mysql.connection.rollback()
                except Exception:
                    pass

        # An earlier version dropped and re-created user_conversations whenever
        # a probe SELECT failed — including on a lock timeout or a dead socket,
        # which silently destroyed every user's active transcript and rolling
        # summary. Schema problems are reported, never "healed" by deleting data.
        try:
            if not _column_exists(cur, "user_conversations", "session_id"):
                print("[UserProfileDB] WARNING: user_conversations lacks session_id — manual migration required")
        except Exception as schema_err:
            print(f"[UserProfileDB] user_conversations schema check skipped: {schema_err}")
            try:
                current_app.mysql.connection.rollback()
            except Exception:
                pass

        # Idempotent migration: add the target_role column to an existing
        # user_profile_summary table (career direction that drives skill-gap and
        # learning-path reasoning). Safe to run every boot.
        try:
            cur.execute("SELECT target_role FROM user_profile_summary LIMIT 0")
        except Exception:
            current_app.mysql.connection.rollback()
            try:
                cur.execute("ALTER TABLE user_profile_summary ADD COLUMN target_role VARCHAR(255) DEFAULT ''")
                current_app.mysql.connection.commit()
            except Exception as alter_err:
                print(f"[UserProfileDB] target_role column migration skipped: {alter_err}")
                try:
                    current_app.mysql.connection.rollback()
                except Exception:
                    pass

        # A person's own goal is private until they share it with their company's
        # HR (goal_service.py): per goal, bound to the company it was shared with.
        _ensure_column(cur, "user_learning_goals", "shared_with_hr", "shared_with_hr TINYINT(1) NOT NULL DEFAULT 0")
        _ensure_column(cur, "user_learning_goals", "shared_company_id", "shared_company_id INT DEFAULT NULL")
        _ensure_column(cur, "user_learning_goals", "shared_at", "shared_at DATETIME DEFAULT NULL")
        # The company the person was in when they wrote the goal. Nullable, never
        # backfilled, and not a visibility rule (that is shared_company_id).
        _ensure_column(cur, "user_learning_goals", "company_id", "company_id INT DEFAULT NULL")
        try:
            _goal_company_column = _column_exists(cur, "user_learning_goals", "company_id")
        except Exception:
            current_app.mysql.connection.rollback()

        if not _column_exists(cur, "user_skills", "numeric_level"):
            cur.execute("ALTER TABLE user_skills ADD COLUMN numeric_level INT DEFAULT NULL")
            current_app.mysql.connection.commit()

        # Idempotent migration: add the canonical `category` column to an existing
        # user_skills table (competency.skill_category buckets skills for the UI +
        # gap cards). Safe to run every boot.
        try:
            cur.execute("SELECT category FROM user_skills LIMIT 0")
        except Exception:
            current_app.mysql.connection.rollback()
            try:
                cur.execute("ALTER TABLE user_skills ADD COLUMN category VARCHAR(60) DEFAULT NULL")
                current_app.mysql.connection.commit()
            except Exception as alter_err:
                print(f"[UserProfileDB] user_skills.category migration skipped: {alter_err}")
                try:
                    current_app.mysql.connection.rollback()
                except Exception:
                    pass

        # Idempotent migration: the CV studio's layout choices (cv_service.normalise_prefs
        # JSON) live on the profile summary row, so GDPR export/erase already cover them.
        try:
            cur.execute("SELECT cv_prefs FROM user_profile_summary LIMIT 0")
        except Exception:
            current_app.mysql.connection.rollback()
            try:
                cur.execute("ALTER TABLE user_profile_summary ADD COLUMN cv_prefs TEXT DEFAULT NULL")
                current_app.mysql.connection.commit()
            except Exception as alter_err:
                print(f"[UserProfileDB] cv_prefs column migration skipped: {alter_err}")
                try:
                    current_app.mysql.connection.rollback()
                except Exception:
                    pass

        # Idempotent migration: add the cert-expiry reminder marker to an existing
        # user_certifications table (so the daily cert-expiry job can dedupe). Safe
        # to run every boot — a duplicate-column error just rolls back and is ignored.
        try:
            cur.execute("SELECT expiry_reminded_for FROM user_certifications LIMIT 0")
        except Exception:
            current_app.mysql.connection.rollback()
            try:
                cur.execute("ALTER TABLE user_certifications ADD COLUMN expiry_reminded_for VARCHAR(20) DEFAULT NULL")
                current_app.mysql.connection.commit()
            except Exception as alter_err:
                print(f"[UserProfileDB] expiry_reminded_for column migration skipped: {alter_err}")
                try:
                    current_app.mysql.connection.rollback()
                except Exception:
                    pass

        # Idempotent migration: tag conversation_history rows with the AI tool
        # they last ran in (chat vs profiler) so the shared sidebar can badge
        # them and open the right surface from Mind-Map.
        try:
            cur.execute("SELECT mode FROM conversation_history LIMIT 0")
        except Exception:
            current_app.mysql.connection.rollback()
            try:
                cur.execute(
                    "ALTER TABLE conversation_history ADD COLUMN mode VARCHAR(20) NOT NULL DEFAULT 'chat'"
                )
                current_app.mysql.connection.commit()
            except Exception as alter_err:
                print(f"[UserProfileDB] conversation_history.mode migration skipped: {alter_err}")
                try:
                    current_app.mysql.connection.rollback()
                except Exception:
                    pass

        # DB-authoritative conversation state (app1/conversation_state.py):
        # optimistic-concurrency revision, the in-session summary, and per-session
        # flags (profiler handoff) that used to live in per-worker dicts.
        _ensure_column(cur, "conversation_history", "rev", "rev INT NOT NULL DEFAULT 0")
        _ensure_column(cur, "conversation_history", "summary", "summary TEXT DEFAULT NULL")
        _ensure_column(cur, "conversation_history", "summary_msg_count",
                       "summary_msg_count INT NOT NULL DEFAULT 0")
        _ensure_column(cur, "conversation_history", "state_json", "state_json TEXT DEFAULT NULL")
        _ensure_index(cur, "conversation_history", "idx_user_session", "username, session_id")
        _ensure_index(cur, "conversation_history", "idx_user_mode_updated", "username, mode, updated_at")
        _ensure_index(cur, "user_memories", "idx_user_updated", "username, updated_at")
        _backfill_conversation_state(cur)

        cur.close()
        _tables_ensured = True
    except Exception as e:
        print(f"[UserProfileDB] Table creation error: {e}")


# ── Skills CRUD ──

# Canonical employee-facing skill-level enum. add_skill/update_skill_level
# validate against this (parity with languages, which already coerced) so an
# invalid level can never silently fail the ENUM insert.
SKILL_LEVELS = ("begynder", "mellem", "avanceret", "ekspert")


def is_valid_skill_level(level):
    return (level or "").strip().lower() in SKILL_LEVELS


def _coerce_skill_level(level):
    t = (level or "").strip().lower()
    return t if t in SKILL_LEVELS else "mellem"


def get_skills(username):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute("SELECT id, skill_name, skill_level, numeric_level, category, source FROM user_skills WHERE username = %s ORDER BY category, skill_name", (username,))
    rows = cur.fetchall()
    cur.close()
    return list(rows)


def add_skill(username, skill_name, skill_level="mellem", source="chatbot"):
    """Add/upsert a skill, canonicalized + deduped + categorized.

    The competency layer canonicalizes the name (so "python"/"Python3"/"JS"
    collapse) and assigns a category. A case-insensitive match against any
    existing row is treated as the SAME skill (source-merge): the level is
    upgraded but never downgraded — a CV import must not knock a manually-set
    'ekspert' down to 'mellem'. The level is validated (coerced into the enum)
    so the insert can never silently fail.
    """
    from competency import canonical_skill, skill_category, level_to_score
    name = canonical_skill(skill_name)
    if not name:
        return False
    level = _coerce_skill_level(skill_level)
    category = skill_category(name)
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    # Serialize import/manual merges on the owning user before selecting a claim.
    cur.execute("SELECT id FROM users WHERE username=%s FOR UPDATE", (username,))
    cur.execute(
        "SELECT id, skill_name, skill_level, numeric_level, source FROM user_skills "
        "WHERE username = %s AND LOWER(skill_name) = LOWER(%s) LIMIT 1",
        (username, name),
    )
    existing = cur.fetchone()
    if existing:
        best = level if level_to_score(level) >= level_to_score(existing["skill_level"]) else existing["skill_level"]
        cur.execute(
            "UPDATE user_skills SET skill_name = %s, skill_level = %s, numeric_level = %s, category = %s, source = %s WHERE id = %s",
            (name, best, max(level_to_score(level), existing.get("numeric_level") or level_to_score(existing["skill_level"])), category, source if level_to_score(level) > (existing.get("numeric_level") or level_to_score(existing["skill_level"])) else existing.get("source", source), existing["id"]),
        )
    else:
        cur.execute(
            "INSERT INTO user_skills (username, skill_name, skill_level, category, source) VALUES (%s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE skill_level = VALUES(skill_level), category = VALUES(category), source = VALUES(source)",
            (username, name, level, category, source),
        )
    current_app.mysql.connection.commit()
    cur.close()
    return True


def remove_skill(username, skill_name):
    # Case-insensitive so the delete matches both legacy and canonical rows.
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_skills WHERE username = %s AND LOWER(skill_name) = LOWER(%s)", (username, (skill_name or "").strip()))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


def update_skill_level(username, skill_name, new_level):
    # Validate the level (coerce into the enum) + match case-insensitively, and
    # refresh the category in case the row predates canonicalization.
    from competency import skill_category
    level = _coerce_skill_level(new_level)
    name = (skill_name or "").strip()
    cur = current_app.mysql.connection.cursor()
    cur.execute("UPDATE user_skills SET skill_level = %s, numeric_level = NULL, source = 'manual', category = %s WHERE username = %s AND LOWER(skill_name) = LOWER(%s)",
                (level, skill_category(name), username, name))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


# ── Experience CRUD ──

def get_experience(username):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute("SELECT * FROM user_experience WHERE username = %s ORDER BY COALESCE(end_year, 9999) DESC, start_year DESC", (username,))
    rows = cur.fetchall()
    cur.close()
    return list(rows)


def _coerce_year(v):
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def add_experience(username, title, company="", start_year=None, end_year=None, is_current=False, description=""):
    # Date sanity: a current role has no end year; transposed years (start > end)
    # are swapped so the timeline never renders a negative duration.
    is_current = bool(is_current)
    sy, ey = _coerce_year(start_year), _coerce_year(end_year)
    if is_current:
        ey = None
    if sy and ey and sy > ey:
        sy, ey = ey, sy
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "INSERT INTO user_experience (username, title, company, start_year, end_year, is_current, description) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (username, title.strip(), company.strip(), sy, ey, int(is_current), description.strip() if description else None)
    )
    current_app.mysql.connection.commit()
    new_id = cur.lastrowid
    cur.close()
    return new_id


def remove_experience(username, experience_id):
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_experience WHERE id = %s AND username = %s", (experience_id, username))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


def update_experience(username, experience_id, **fields):
    if not fields:
        return False
    allowed = {"title", "company", "start_year", "end_year", "is_current", "description"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    for year_key in ("start_year", "end_year"):
        if year_key in updates:
            updates[year_key] = _coerce_year(updates[year_key])
    if not updates:
        return False
    set_clause = ", ".join(f"{k} = %s" for k in updates)
    values = list(updates.values()) + [experience_id, username]
    cur = current_app.mysql.connection.cursor()
    cur.execute(f"UPDATE user_experience SET {set_clause} WHERE id = %s AND username = %s", tuple(values))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


# ── Education CRUD ──

def get_education(username):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute("SELECT * FROM user_education WHERE username = %s ORDER BY COALESCE(year_completed, 9999) DESC", (username,))
    rows = cur.fetchall()
    cur.close()
    return list(rows)


def add_education(username, degree, institution="", year_completed=None, description=""):
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "INSERT INTO user_education (username, degree, institution, year_completed, description) "
        "VALUES (%s, %s, %s, %s, %s)",
        (username, degree.strip(), (institution or "").strip(), _coerce_year(year_completed),
         description.strip() if description else None)
    )
    current_app.mysql.connection.commit()
    new_id = cur.lastrowid
    cur.close()
    return new_id


def remove_education(username, education_id):
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_education WHERE id = %s AND username = %s", (education_id, username))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


def update_education(username, education_id, **fields):
    """Update an existing education entry."""
    if not fields:
        return False
    allowed = {"degree", "institution", "year_completed", "description"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if "year_completed" in updates:
        updates["year_completed"] = _coerce_year(updates["year_completed"])
    if not updates:
        return False
    set_clause = ", ".join(f"{k} = %s" for k in updates)
    values = list(updates.values()) + [education_id, username]
    cur = current_app.mysql.connection.cursor()
    cur.execute(f"UPDATE user_education SET {set_clause} WHERE id = %s AND username = %s", tuple(values))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


# ── Completed Courses CRUD ──

def get_completed_courses(username):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute("SELECT * FROM user_completed_courses WHERE username = %s ORDER BY added_at DESC", (username,))
    rows = cur.fetchall()
    cur.close()
    return list(rows)


def add_completed_course(username, course_title, course_handle=None, vendor="", completed_date=None, certificate_note=None):
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "INSERT INTO user_completed_courses (username, course_title, course_handle, vendor, completed_date, certificate_note) "
        "VALUES (%s, %s, %s, %s, %s, %s) "
        "ON DUPLICATE KEY UPDATE vendor = VALUES(vendor), completed_date = VALUES(completed_date), certificate_note = VALUES(certificate_note)",
        (username, course_title.strip(), course_handle, vendor.strip(), completed_date, certificate_note)
    )
    current_app.mysql.connection.commit()
    cur.close()
    return True


def remove_completed_course(username, course_title):
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_completed_courses WHERE username = %s AND course_title = %s", (username, course_title.strip()))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


# ── Certifications CRUD ──
# First-class certifications (distinct from completed courses): a real credential
# with an issuer, optional issue/expiry dates, credential id and verify URL. The
# profile UI derives a validity state (gyldig / udløber snart / udløbet) from
# expiry_date. Dates are stored as free-form strings ('YYYY', 'YYYY-MM' or
# 'YYYY-MM-DD') so partial dates from a CV survive round-trips.

def get_certifications(username):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute(
        "SELECT id, name, issuer, issue_date, expiry_date, credential_id, credential_url "
        "FROM user_certifications WHERE username = %s ORDER BY added_at DESC",
        (username,)
    )
    rows = cur.fetchall()
    cur.close()
    return list(rows)


def add_certification(username, name, issuer="", issue_date=None, expiry_date=None,
                      credential_id=None, credential_url=None, source="manual"):
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "INSERT INTO user_certifications "
        "(username, name, issuer, issue_date, expiry_date, credential_id, credential_url, source) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (username, name.strip()[:255], (issuer or "").strip()[:255],
         (issue_date or None), (expiry_date or None),
         (credential_id or None), (credential_url or None), source)
    )
    current_app.mysql.connection.commit()
    new_id = cur.lastrowid
    cur.close()
    return new_id


def remove_certification(username, certification_id):
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_certifications WHERE id = %s AND username = %s", (certification_id, username))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


def update_certification(username, certification_id, **fields):
    allowed = {"name", "issuer", "issue_date", "expiry_date", "credential_id", "credential_url"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not updates:
        return False
    set_clause = ", ".join(f"{k} = %s" for k in updates)
    values = list(updates.values()) + [certification_id, username]
    cur = current_app.mysql.connection.cursor()
    cur.execute(f"UPDATE user_certifications SET {set_clause} WHERE id = %s AND username = %s", tuple(values))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


# ── Languages CRUD ──

_LANGUAGE_LEVELS = ("begynder", "mellem", "flydende", "modersmaal")


def get_languages(username):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute(
        "SELECT id, language, proficiency FROM user_languages WHERE username = %s "
        "ORDER BY FIELD(proficiency,'modersmaal','flydende','mellem','begynder'), language",
        (username,)
    )
    rows = cur.fetchall()
    cur.close()
    return list(rows)


def add_language(username, language, proficiency="mellem", source="manual"):
    if proficiency not in _LANGUAGE_LEVELS:
        proficiency = "mellem"
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "INSERT INTO user_languages (username, language, proficiency, source) VALUES (%s, %s, %s, %s) "
        "ON DUPLICATE KEY UPDATE proficiency = VALUES(proficiency), source = VALUES(source)",
        (username, language.strip()[:100], proficiency, source)
    )
    current_app.mysql.connection.commit()
    cur.close()
    return True


def remove_language(username, language):
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_languages WHERE username = %s AND language = %s", (username, language.strip()))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


def update_language_level(username, language, new_level):
    if new_level not in _LANGUAGE_LEVELS:
        return False
    cur = current_app.mysql.connection.cursor()
    cur.execute("UPDATE user_languages SET proficiency = %s WHERE username = %s AND language = %s",
                (new_level, username, language.strip()))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


# ── Portfolio Links CRUD ──
# External links the learner wants on their profile: LinkedIn, GitHub, a
# portfolio site, a published cert, etc. `kind` drives the icon in the UI.

_PORTFOLIO_KINDS = ("linkedin", "github", "portfolio", "website", "certificate", "other", "link")


def _infer_link_kind(url):
    u = (url or "").lower()
    if "linkedin." in u:
        return "linkedin"
    if "github." in u or "gitlab." in u:
        return "github"
    if "behance." in u or "dribbble." in u or "portfolio" in u:
        return "portfolio"
    return "website"


def get_portfolio_links(username):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute("SELECT id, label, url, kind FROM user_portfolio_links WHERE username = %s ORDER BY added_at DESC", (username,))
    rows = cur.fetchall()
    cur.close()
    return list(rows)


def add_portfolio_link(username, label, url, kind=None, source="manual"):
    url = (url or "").strip()
    if not url:
        return None
    if kind not in _PORTFOLIO_KINDS:
        kind = _infer_link_kind(url)
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "INSERT INTO user_portfolio_links (username, label, url, kind, source) VALUES (%s, %s, %s, %s, %s)",
        (username, (label or "").strip()[:150] or url[:150], url[:500], kind, source)
    )
    current_app.mysql.connection.commit()
    new_id = cur.lastrowid
    cur.close()
    return new_id


def update_portfolio_link(username, link_id, label=None, url=None, kind=None):
    """Edit a portfolio link (label/url/kind). Re-infers kind from a changed URL
    when no explicit kind is given. Returns True if a row was updated."""
    sets, params = [], []
    if url is not None:
        u = (url or "").strip()
        if not u:
            return False
        sets.append("url = %s")
        params.append(u[:500])
        if kind not in _PORTFOLIO_KINDS:
            kind = _infer_link_kind(u)
    if label is not None:
        sets.append("label = %s")
        params.append((label or "").strip()[:150] or (url or "").strip()[:150])
    if kind in _PORTFOLIO_KINDS:
        sets.append("kind = %s")
        params.append(kind)
    if not sets:
        return False
    params.extend([link_id, username])
    cur = current_app.mysql.connection.cursor()
    cur.execute(f"UPDATE user_portfolio_links SET {', '.join(sets)} WHERE id = %s AND username = %s", tuple(params))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


def remove_portfolio_link(username, link_id):
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_portfolio_links WHERE id = %s AND username = %s", (link_id, username))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


# ── User Memories (atomic free-form facts) ──
# The AI's working memory ABOUT the user — preferences, life context, traits,
# interests that don't fit a structured profile section. Surfaced on the
# Mind-Map and injected (relevance-filtered) into every chat turn.

_MEMORY_CATEGORIES = ("praeference", "maal", "kontekst", "personlighed", "interesse", "andet",
                      "wishlist", "reminder")

# Danish + English stopwords for the lightweight relevance scorer. Small on
# purpose — this is keyword overlap, not NLP.
_MEMORY_STOPWORDS = {
    "og", "i", "jeg", "det", "at", "en", "den", "til", "er", "som", "på", "de",
    "med", "han", "af", "for", "ikke", "der", "var", "mig", "men", "et", "har",
    "om", "vi", "min", "havde", "ham", "hun", "nu", "over", "da", "fra", "du",
    "ud", "sin", "dem", "os", "op", "man", "hans", "hvor", "eller", "hvad", "skal",
    "kan", "vil", "være", "blev", "her", "dig", "din", "the", "a", "to", "of",
    "and", "is", "in", "it", "you", "my", "me", "we", "on", "with",
}


def _memory_tokens(text):
    """Lowercase alnum tokens minus stopwords (for the relevance scorer)."""
    import re
    toks = re.findall(r"[a-zA-ZæøåÆØÅ0-9]+", (text or "").lower())
    return {t for t in toks if len(t) > 2 and t not in _MEMORY_STOPWORDS}


def get_memories(username, limit=None):
    """List a user's memories (newest first). `limit` caps the row scan — the
    Mind-Map/CRUD callers want everything (limit=None); the per-turn relevance
    selector passes a cap so cost stays bounded as the store grows."""
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    sql = ("SELECT id, category, label, detail, source, confidence, used_count, "
           "last_used_at, created_at, updated_at "
           "FROM user_memories WHERE username = %s ORDER BY updated_at DESC")
    params = [username]
    if limit:
        sql += " LIMIT %s"
        params.append(int(limit))
    cur.execute(sql, tuple(params))
    rows = cur.fetchall()
    cur.close()
    return list(rows)


def add_memory(username, label, category="andet", detail=None, source="ai", confidence=0.8):
    """Upsert a memory (INSERT ... ON DUPLICATE KEY UPDATE on (username, label)).
    Authoritative truncation point: label -> 200 chars, detail -> 5000, empty
    detail -> NULL. Re-calling with the same label overwrites its
    category/detail/source/confidence."""
    label = (label or "").strip()[:200]
    if not label:
        return None
    if category not in _MEMORY_CATEGORIES:
        category = "andet"
    detail = str(detail)[:5000] if detail else None
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "INSERT INTO user_memories (username, category, label, detail, source, confidence) "
        "VALUES (%s, %s, %s, %s, %s, %s) "
        "ON DUPLICATE KEY UPDATE category = VALUES(category), detail = VALUES(detail), "
        "source = VALUES(source), confidence = VALUES(confidence)",
        (username, category, label, detail, source, float(confidence or 0.8))
    )
    current_app.mysql.connection.commit()
    new_id = cur.lastrowid
    cur.close()
    return new_id


def update_memory(username, memory_id, **fields):
    allowed = {"category", "label", "detail", "confidence"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "category" in updates and updates["category"] not in _MEMORY_CATEGORIES:
        updates.pop("category")
    # Enforce the same column limits as add_memory (the PUT path reaches here).
    if "label" in updates:
        updates["label"] = str(updates["label"]).strip()[:200]
        if not updates["label"]:
            updates.pop("label")
    if "detail" in updates:
        updates["detail"] = str(updates["detail"])[:5000]
    if not updates:
        return False
    set_clause = ", ".join(f"{k} = %s" for k in updates)
    values = list(updates.values()) + [memory_id, username]
    cur = current_app.mysql.connection.cursor()
    cur.execute(f"UPDATE user_memories SET {set_clause} WHERE id = %s AND username = %s", tuple(values))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    if affected > 0:
        _resync_knowledge(username)
    return affected > 0


def _resync_knowledge(username):
    """Mind-map edits/deletes must reach the AI's recall index at once (N-5.2),
    not after the 5-minute sync throttle. Never raises."""
    try:
        from app1 import user_knowledge
        user_knowledge.sync_user(username, force=True)
    except Exception:
        pass


def remove_memory(username, memory_id):
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_memories WHERE id = %s AND username = %s", (memory_id, username))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    if affected > 0:
        _resync_knowledge(username)
    return affected > 0


def touch_memories(username, memory_ids):
    """Mark memories as used this turn: bump used_count + last_used_at. Guarded."""
    ids = [int(i) for i in (memory_ids or []) if str(i).strip().isdigit()]
    if not ids:
        return 0
    placeholders = ", ".join(["%s"] * len(ids))
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        f"UPDATE user_memories SET used_count = used_count + 1, last_used_at = NOW() "
        f"WHERE username = %s AND id IN ({placeholders})",
        tuple([username] + ids)
    )
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected


def select_relevant_memories(username, query_text, limit=6, scan_cap=120, min_confidence=0.5):
    """Pick the memories to inject for one turn. Each returned dict carries a
    `_relevant` flag: True when it actually matched the query (keyword overlap),
    False for the recency fallback. Callers inject all of them for ambient
    personalisation but only count the `_relevant` ones as "used" — so used_count
    stays meaningful and the memory_used signal isn't noisy.

    Bounds cost: scans at most `scan_cap` rows and drops very-low-confidence
    inferences (`min_confidence`). NOTE: the tokenizer is Danish/Latin-optimised,
    so non-Latin-script memories never keyword-match and only appear via the
    recency fallback — which is safe (just not relevance-boosted).
    """
    try:
        memories = get_memories(username, limit=scan_cap)
    except Exception:
        return []
    memories = [m for m in memories
                if m.get("confidence") is None or float(m.get("confidence") or 0) >= min_confidence]
    if not memories:
        return []
    q_tokens = _memory_tokens(query_text)
    scored = []
    for m in memories:
        m_tokens = _memory_tokens((m.get("label") or "") + " " + (m.get("detail") or ""))
        scored.append((len(q_tokens & m_tokens), m))
    # Anything with overlap is relevant; sort by overlap desc, then recency (input
    # order is already updated_at DESC). Stable sort preserves recency tie-break.
    relevant = [dict(m, _relevant=True)
                for ov, m in sorted(scored, key=lambda x: x[0], reverse=True) if ov > 0]
    if relevant:
        return relevant[:limit]
    # No keyword hit — inject a couple of recent memories for ambient
    # personalisation, tagged _relevant=False so they aren't counted as "used".
    return [dict(m, _relevant=False) for m in memories[: min(limit, 3)]]


_MEMORY_CATEGORY_LABELS = {
    "praeference": "Præference", "maal": "Mål", "kontekst": "Kontekst",
    "personlighed": "Personlighed", "interesse": "Interesse", "andet": "Andet",
    "wishlist": "Gemt til senere", "reminder": "Påmindelse",
}


def format_memories_for_ai(memories, include_ids=False):
    """Compact text block of memories for the system context. Empty -> ''.

    ``include_ids`` prefixes each line with ``[#id]`` (like the profile layer's
    ids) so forget_about_user can target the exact memory the user means.
    """
    if not memories:
        return ""
    lines = []
    for m in memories[:12]:
        cat = _MEMORY_CATEGORY_LABELS.get(m.get("category"), "Andet")
        ref = f"[#{m['id']}]" if include_ids and m.get("id") is not None else ""
        line = f"- {ref}[{cat}] {m.get('label')}"
        if m.get("detail"):
            line += f": {m['detail']}"
        lines.append(line)
    return "\n".join(lines)


# ── Profile completeness (drives the AI Profiler) ──

# (key, human label, predicate over the full-profile dict)
_COMPLETENESS_SECTIONS = [
    ("headline", "Overskrift", lambda p: bool((p.get("headline") or "").strip())),
    ("skills", "Kompetencer", lambda p: len(p.get("skills") or []) > 0),
    ("experience", "Erfaring", lambda p: len(p.get("experience") or []) > 0),
    ("education", "Uddannelse", lambda p: len(p.get("education") or []) > 0),
    ("certifications", "Certificeringer", lambda p: len(p.get("certifications") or []) > 0),
    ("languages", "Sprog", lambda p: len(p.get("languages") or []) > 0),
    ("goals", "Karrieremål", lambda p: bool((p.get("goals") or "").strip()) or len(p.get("learning_goals") or []) > 0),
    ("preferred_format", "Læringspræferencer", lambda p: bool((p.get("preferred_format") or "").strip()) or bool((p.get("preferred_location") or "").strip())),
]


def _section_strength(key, p):
    """Depth score 0.0–1.0 for one completeness section.

    Binary `done` only knows "has the user touched this section". `strength`
    is depth-aware (how MANY items, whether levels/dates are filled, whether a
    target role anchors the goals) so the profiler can target the *weakest*
    real section instead of treating one shallow item as a full section, and
    so the ring/recommendation signal means something. Always returns 0.0 when
    the section is empty (so strength==0 ⇔ not done).
    """
    try:
        if key == "headline":
            h = (p.get("headline") or "").strip()
            return 0.0 if not h else (1.0 if len(h) >= 12 else 0.6)
        if key == "preferred_format":
            fmt = bool((p.get("preferred_format") or "").strip())
            loc = bool((p.get("preferred_location") or "").strip())
            return 1.0 if (fmt and loc) else (0.6 if (fmt or loc) else 0.0)
        if key == "goals":
            goal_txt = bool((p.get("goals") or "").strip())
            lg = len(p.get("learning_goals") or []) > 0
            role = bool((p.get("target_role") or "").strip())
            signals = sum((goal_txt, lg, role))
            return min(1.0, signals / 2.0)  # 2+ signals = full strength
        if key == "skills":
            items = p.get("skills") or []
            n = len(items)
            leveled = sum(1 for s in items if (s.get("level") or s.get("skill_level")))
            base = min(1.0, n / 4.0)
            # reward graded skills (a profile of 4 unlabelled skills is weaker
            # than 4 with levels)
            return round(min(1.0, base * (0.75 + 0.25 * (leveled / n if n else 0))), 3)
        # count-based sections (experience/education/certifications/languages)
        items = p.get(key) or []
        n = len(items)
        if n <= 0:
            return 0.0
        return 1.0 if n >= 3 else (0.8 if n == 2 else 0.5)
    except Exception:
        return 0.0


def unlocked_help(p):
    """What the AI can do FOR the user given what it already knows (N-5.1).

    The profile is context for the help, not a form to finish: instead of "x of 8
    fields / missing: ..." the UI shows what this knowledge makes possible, plus one
    soft next step phrased as a benefit. Returns ``(unlocked, next_help)``.
    """
    p = p or {}
    unlocked = []
    role = (p.get("target_role") or "").strip()
    if p.get("skills"):
        unlocked.append("anbefale kurser, der bygger videre på dine kompetencer")
    if role:
        unlocked.append("finde kurser mod dit mål: " + role)
    if p.get("experience"):
        unlocked.append("vælge det rigtige niveau ud fra din erfaring")
    if p.get("certifications"):
        unlocked.append("undgå kurser, du allerede har bevis på")
    if p.get("learning_goals") or (p.get("goals") or "").strip():
        unlocked.append("lave en læringssti mod dine mål")
    if (p.get("preferred_format") or "").strip() or (p.get("preferred_location") or "").strip():
        unlocked.append("filtrere efter den form og det sted, du foretrækker")
    if p.get("education"):
        unlocked.append("matche dit uddannelsesniveau")
    if not unlocked:
        unlocked.append("give generelle anbefalinger, indtil jeg kender dig bedre")
    if not role:
        nxt = "Fortæl, hvor du gerne vil hen, så kan jeg finde kurser mod det."
    elif not p.get("skills"):
        nxt = "Fortæl, hvad du er god til, så kan jeg ramme niveauet bedre."
    elif not p.get("experience"):
        nxt = "Fortæl kort om dit nuværende job, så kan jeg tilpasse forslagene."
    else:
        nxt = "Jeg har nok til at give dig gode forslag. Spørg mig, hvad du vil."
    return unlocked, nxt


def profile_completeness(username, profile=None):
    """Return a completeness report driving the AI Profiler's "complete me to
    100%" loop.

    Keys:
      pct          — binary done/total percentage (UNCHANGED contract: 8
                     sections, one shallow item counts the whole section).
      done, total  — binary counts (8 sections).
      sections     — [{key, label, done, strength}] where strength is the
                     depth-aware 0..1 score.
      missing      — labels of not-done sections.
      weighted_pct — depth-aware percentage (mean strength × 100) used by the
                     ring/handoff so a barely-touched profile doesn't read as
                     "done".
      weakest      — key of the lowest-strength section (the profiler's next
                     best question target); None when fully complete.
      target_role  — the user's stated career direction (drives gap reasoning).

    Accepts a pre-fetched full-profile dict (to avoid a second DB round-trip).
    """
    try:
        p = profile if profile is not None else get_full_profile(username)
    except Exception:
        p = {}
    p = p or {}
    sections = []
    for key, label, pred in _COMPLETENESS_SECTIONS:
        try:
            done = bool(pred(p))
        except Exception:
            done = False
        strength = round(_section_strength(key, p), 3)
        sections.append({"key": key, "label": label, "done": done, "strength": strength})
    done_count = sum(1 for s in sections if s["done"])
    total = len(sections)
    weighted = round(sum(s["strength"] for s in sections) / total * 100) if total else 0
    # Weakest real target: prefer the lowest-strength section; ties broken by
    # the canonical section order (experience/skills before niceties).
    incomplete = [s for s in sections if s["strength"] < 1.0]
    weakest = min(incomplete, key=lambda s: s["strength"])["key"] if incomplete else None
    unlocked, next_help = unlocked_help(p)
    return {
        "pct": round(done_count / total * 100) if total else 0,
        "done": done_count,
        "total": total,
        "unlocked": unlocked,
        "next_help": next_help,
        "sections": sections,
        "missing": [s["label"] for s in sections if not s["done"]],
        "weighted_pct": weighted,
        "weakest": weakest,
        "target_role": (p.get("target_role") or "").strip(),
    }


# ── Profile Summary CRUD ──

def get_profile_summary(username):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute("SELECT * FROM user_profile_summary WHERE username = %s", (username,))
    row = cur.fetchone()
    cur.close()
    return dict(row) if row else None


def update_profile_summary(username, **fields):
    allowed = {"headline", "bio", "goals", "target_role", "preferred_location", "preferred_format", "budget_range"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not updates:
        return False
    # Upsert
    columns = ["username"] + list(updates.keys())
    placeholders = ", ".join(["%s"] * len(columns))
    on_dup = ", ".join(f"{k} = VALUES({k})" for k in updates)
    values = [username] + list(updates.values())
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        f"INSERT INTO user_profile_summary ({', '.join(columns)}) VALUES ({placeholders}) "
        f"ON DUPLICATE KEY UPDATE {on_dup}",
        tuple(values)
    )
    current_app.mysql.connection.commit()
    cur.close()
    return True


def get_cv_prefs(username):
    """Raw stored CV-studio prefs (JSON text) or None; cv_service normalises them."""
    cur = current_app.mysql.connection.cursor()
    cur.execute("SELECT cv_prefs FROM user_profile_summary WHERE username = %s", (username,))
    row = cur.fetchone()
    cur.close()
    if not row:
        return None
    return row.get("cv_prefs") if isinstance(row, dict) else row[0]


def set_cv_prefs(username, prefs_json):
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "INSERT INTO user_profile_summary (username, cv_prefs) VALUES (%s, %s) "
        "ON DUPLICATE KEY UPDATE cv_prefs = VALUES(cv_prefs)",
        (username, (prefs_json or "")[:4000]),
    )
    current_app.mysql.connection.commit()
    cur.close()
    return True


# ── Learning Goals CRUD ──

_GOAL_STATUSES = ("aktiv", "fuldfoert", "paa_pause")


def get_learning_goals(username, company_id=None):
    """The person's own goals, read through ``goal_service.own_goals``.

    Rows keep the profile shape the profile snapshot, check-ins and goal tools
    use: ``status`` is the stored slug (aktiv/fuldfoert/paa_pause); ``shared``
    says whether the goal is shared with ``company_id``'s HR (False without one)."""
    import goal_service
    ensure_tables()  # the sharing columns are added there; cheap once cached
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    try:
        goals = goal_service.own_goals(cur, username, company_id)
    finally:
        cur.close()
    return [{"id": g["id"], "title": g["title"], "description": g["description"] or None,
             "target_date": g["target_date"], "status": goal_service.OWN_STATUS_SLUG[g["status"]],
             "created_at": g["created_at"], "updated_at": g["updated_at"], "shared": g["shared"]}
            for g in goals]


def add_learning_goal(username, title, description="", target_date=None, company_id=None):
    """``company_id``: the company the person belonged to when they wrote the goal
    (provenance only; visibility is ``shared_company_id``, see goal_service)."""
    cur = current_app.mysql.connection.cursor()
    values = (username, title.strip()[:255], (description or "").strip() or None,
              (target_date or "").strip()[:50] or None)
    if company_id and _goal_company_column:
        cur.execute(
            "INSERT INTO user_learning_goals (username, title, description, target_date, status, company_id) "
            "VALUES (%s, %s, %s, %s, 'aktiv', %s)", values + (company_id,))
    else:
        cur.execute(
            "INSERT INTO user_learning_goals (username, title, description, target_date, status) "
            "VALUES (%s, %s, %s, %s, 'aktiv')", values)
    goal_id = cur.lastrowid
    current_app.mysql.connection.commit()
    cur.close()
    return goal_id


def update_learning_goal(username, goal_id, **fields):
    allowed = {"title", "description", "target_date", "status"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "status" in updates and updates["status"] not in _GOAL_STATUSES:
        updates.pop("status")
    if not updates:
        return False
    sets = ", ".join(f"{k} = %s" for k in updates)
    vals = list(updates.values()) + [username, goal_id]
    cur = current_app.mysql.connection.cursor()
    cur.execute(f"UPDATE user_learning_goals SET {sets} WHERE username = %s AND id = %s", tuple(vals))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


def delete_learning_goal(username, goal_id):
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_learning_goals WHERE username = %s AND id = %s", (username, goal_id))
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


# ── Learning Paths CRUD (persisted, AI-built sequences) ──

import json as _json_lp


def save_learning_path(username, title, steps, *, goal="", source="ai",
                       total_cost=None, total_duration_days=None):
    """Persist (or replace the newest same-title) learning path for a user.

    `steps` is a list of step dicts; stored as JSON. Returns the path id.
    Replacing-by-title keeps a re-generated path from piling up duplicates
    while a genuinely new goal gets its own row.
    """
    title = (title or "Din læringssti").strip()[:255]
    steps_json = _json_lp.dumps(steps or [], ensure_ascii=False, default=str)
    cur = current_app.mysql.connection.cursor()
    # Supersede the most recent active path with the same title (idempotent re-save).
    cur.execute(
        "SELECT id FROM user_learning_paths WHERE username = %s AND title = %s "
        "AND status = 'aktiv' ORDER BY updated_at DESC LIMIT 1",
        (username, title),
    )
    row = cur.fetchone()
    existing_id = (row[0] if not isinstance(row, dict) else row.get("id")) if row else None
    if existing_id:
        # Versioned saves (N-4.4): keep the state being replaced instead of losing it.
        try:
            cur.execute(
                "INSERT INTO user_learning_path_versions (path_id, username, goal, steps) "
                "SELECT id, username, goal, steps FROM user_learning_paths WHERE id = %s AND username = %s",
                (existing_id, username),
            )
        except Exception as _ve:  # table missing on a not-yet-migrated DB: never block the save
            current_app.logger.debug("learning path version skipped: %s", _ve)
        cur.execute(
            "UPDATE user_learning_paths SET goal = %s, steps = %s, total_cost = %s, "
            "total_duration_days = %s, source = %s WHERE username = %s AND id = %s",
            ((goal or "")[:500], steps_json, total_cost, total_duration_days,
             source, username, existing_id),
        )
        path_id = existing_id
    else:
        cur.execute(
            "INSERT INTO user_learning_paths (username, title, goal, steps, total_cost, "
            "total_duration_days, source, status) VALUES (%s, %s, %s, %s, %s, %s, %s, 'aktiv')",
            (username, title, (goal or "")[:500], steps_json, total_cost,
             total_duration_days, source),
        )
        path_id = cur.lastrowid
    current_app.mysql.connection.commit()
    cur.close()
    return path_id


def _row_to_path(row):
    d = dict(row)
    try:
        d["steps"] = _json_lp.loads(d.get("steps") or "[]")
    except Exception:
        d["steps"] = []
    return d


def get_learning_paths(username, limit=10, include_archived=False):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    status_clause = "" if include_archived else "AND status <> 'arkiveret' "
    cur.execute(
        "SELECT id, title, goal, steps, total_cost, total_duration_days, source, "
        "status, created_at, updated_at FROM user_learning_paths "
        "WHERE username = %s " + status_clause +
        "ORDER BY (status = 'aktiv') DESC, updated_at DESC LIMIT %s",
        (username, int(limit)),
    )
    rows = cur.fetchall()
    cur.close()
    return [_row_to_path(r) for r in rows]


def get_learning_path(username, path_id):
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute(
        "SELECT id, title, goal, steps, total_cost, total_duration_days, source, "
        "status, created_at, updated_at FROM user_learning_paths "
        "WHERE username = %s AND id = %s",
        (username, path_id),
    )
    row = cur.fetchone()
    cur.close()
    return _row_to_path(row) if row else None


def update_learning_path_status(username, path_id, status):
    if status not in ("aktiv", "fuldfoert", "arkiveret"):
        return False
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "UPDATE user_learning_paths SET status = %s WHERE username = %s AND id = %s",
        (status, username, path_id),
    )
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


def toggle_learning_path_step(username, path_id, step_order, done=None):
    """Toggle or set the completion status of a specific step in a learning path."""
    path = get_learning_path(username, path_id)
    if not path:
        return None
    steps = path.get("steps") or []
    found = False
    try:
        step_order = int(step_order)
    except (TypeError, ValueError):
        return None
    all_done = True
    for idx, s in enumerate(steps):
        if not isinstance(s, dict):
            all_done = False
            continue
        s_order = s.get("order") or idx + 1
        if s_order == step_order:
            if s.get('completion_source') == 'verified_order':
                return path
            current_done = bool(s.get("done", False))
            new_done = (not current_done) if done is None else bool(done)
            s["done"] = new_done
            found = True
        if not s.get("done"):
            all_done = False
    if not found:
        return None
    new_status = path.get("status")
    if all_done and len(steps) > 0:
        new_status = "fuldfoert"
    elif new_status == "fuldfoert" and not all_done:
        new_status = "aktiv"

    steps_json = _json_lp.dumps(steps, ensure_ascii=False, default=str)
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "UPDATE user_learning_paths SET steps = %s, status = %s WHERE username = %s AND id = %s",
        (steps_json, new_status, username, path_id),
    )
    current_app.mysql.connection.commit()
    cur.close()
    return get_learning_path(username, path_id)


def delete_learning_path(username, path_id):
    """Archive a learning path for the user."""
    return update_learning_path_status(username, path_id, "arkiveret")


# ── Full Profile Snapshot (for AI context) ──

def get_full_profile(username):
    """Get a complete profile snapshot for use by the AI chatbot."""
    profile = get_profile_summary(username) or {}
    skills = get_skills(username)
    experience = get_experience(username)
    education = get_education(username)
    courses = get_completed_courses(username)
    try:
        goals = get_learning_goals(username)
    except Exception:
        goals = []
    try:
        certifications = get_certifications(username)
    except Exception:
        certifications = []
    try:
        languages = get_languages(username)
    except Exception:
        languages = []
    try:
        portfolio_links = get_portfolio_links(username)
    except Exception:
        portfolio_links = []
    try:
        learning_paths = get_learning_paths(username, limit=10)
    except Exception:
        learning_paths = []

    return {
        "username": username,
        "learning_goals": [
            {"id": g["id"], "title": g["title"], "description": g.get("description") or "",
             "target_date": g.get("target_date") or "", "status": g["status"]}
            for g in goals
        ],
        "headline": profile.get("headline", ""),
        "bio": profile.get("bio", ""),
        "goals": profile.get("goals", ""),
        "target_role": profile.get("target_role", ""),
        "preferred_location": profile.get("preferred_location", ""),
        "preferred_format": profile.get("preferred_format", ""),
        "budget_range": profile.get("budget_range", ""),
        "skills": [
            {"id": s.get("id"), "name": s["skill_name"], "level": s["skill_level"],
             "category": s.get("category") or "", "source": s.get("source") or "profil", "numeric_level": s.get("numeric_level")}
            for s in skills
        ],
        "experience": [
            {"id": e["id"], "title": e["title"], "company": e["company"],
             "start_year": e["start_year"], "end_year": e["end_year"],
             "is_current": bool(e["is_current"]), "description": e.get("description", "")}
            for e in experience
        ],
        "education": [
            {"id": e["id"], "degree": e["degree"], "institution": e["institution"],
             "year_completed": e["year_completed"], "description": e.get("description", "")}
            for e in education
        ],
        "completed_courses": [
            {"id": c.get("id"), "title": c["course_title"], "vendor": c["vendor"],
             "completed_date": c.get("completed_date", ""), "handle": c.get("course_handle", ""),
             "certificate_note": c.get("certificate_note", "")}
            for c in courses
        ],
        "certifications": [
            {"id": c["id"], "name": c["name"], "issuer": c.get("issuer") or "",
             "issue_date": c.get("issue_date") or "", "expiry_date": c.get("expiry_date") or "",
             "credential_id": c.get("credential_id") or "", "credential_url": c.get("credential_url") or ""}
            for c in certifications
        ],
        "languages": [
            {"id": l["id"], "language": l["language"], "proficiency": l["proficiency"]}
            for l in languages
        ],
        "portfolio_links": [
            {"id": p["id"], "label": p["label"], "url": p["url"], "kind": p.get("kind") or "link"}
            for p in portfolio_links
        ],
        "learning_paths": learning_paths,
    }


# How many rows of each section the per-turn ``profile`` layer shows. The layer is a budgeted
# summary; anything beyond these caps is announced ("+N flere") and read in full with
# get_user_profile(full=true), so the assistant never mistakes a cut-off list for the whole profile.
_PROFILE_LAYER_CAPS = {"goals": 6, "skills": 25, "experience": 8, "education": 5, "courses": 15,
                       "certifications": 10, "languages": 10, "links": 6, "paths": 5}
_PROFILE_FULL_CAP = 100


def format_profile_for_ai(profile_data, include_ids=False, full=False):
    """Format the full profile into a concise text block for the AI system message.

    ``include_ids`` prefixes editable rows with ``[#id]`` so the agent can call
    update_*/remove_* actions (which require an id) without an extra lookup —
    before this the model had no way to edit or remove an entry it could see.

    ``full`` lifts the per-section row caps and text cuts (the get_user_profile tool); the
    default is the compact per-turn summary, which says how many rows it left out.
    """
    if not profile_data:
        return ""

    def _rid(item):
        rid = item.get("id") if include_ids and isinstance(item, dict) else None
        return f"[#{rid}] " if rid not in (None, "") else ""

    def _cap(key):
        return _PROFILE_FULL_CAP if full else _PROFILE_LAYER_CAPS[key]

    def _more(total, key):
        left = total - _cap(key)
        return f" (+{left} flere, hent alle med get_user_profile)" if left > 0 else ""

    def _cut(text, n):
        text = text or ""
        return text if full else text[:n]

    parts = []
    if profile_data.get("headline"):
        parts.append(f"Overskrift: {profile_data['headline']}")
    if profile_data.get("bio"):
        parts.append(f"Bio: {_cut(profile_data['bio'], 400)}")
    if profile_data.get("target_role"):
        parts.append(f"Ønsket rolle/karriereretning: {profile_data['target_role'][:120]}")
    if profile_data.get("goals"):
        parts.append(f"Mål: {profile_data['goals'][:300]}")
    active_goals = [g for g in profile_data.get("learning_goals", []) if g.get("status") == "aktiv"]
    if active_goals:
        gstrs = [_rid(g) + g["title"] + (f" (inden {g['target_date']})" if g.get("target_date") else "")
                 for g in active_goals[:_cap("goals")]]
        parts.append("Aktive udviklingsmål: " + "; ".join(gstrs) + _more(len(active_goals), "goals"))
    if profile_data.get("preferred_location"):
        parts.append(f"Foretrukken lokation: {profile_data['preferred_location']}")
    if profile_data.get("preferred_format"):
        parts.append(f"Foretrukken format: {profile_data['preferred_format']}")
    if profile_data.get("budget_range"):
        parts.append(f"Budget: {profile_data['budget_range']}")

    skills = profile_data.get("skills", [])
    if skills:
        skill_strs = [f"{s['name']} ({s['level']})" for s in skills[:_cap("skills")]]
        parts.append(f"Selvvurderede kompetencer (ikke lederbekræftede): {', '.join(skill_strs)}{_more(len(skills), 'skills')}")

    exp = profile_data.get("experience", [])
    if exp:
        exp_strs = []
        for e in exp[:_cap("experience")]:
            period = f"{e['start_year'] or '?'}-{'nu' if e['is_current'] else (e['end_year'] or '?')}"
            line = f"{_rid(e)}{e['title']} @ {e['company']} ({period})"
            desc = (e.get('description') or '').strip()
            if desc:
                line += f" — {_cut(desc, 120)}"
            exp_strs.append(line)
        parts.append(f"Erfaring: {'; '.join(exp_strs)}{_more(len(exp), 'experience')}")

    edu = profile_data.get("education", [])
    if edu:
        edu_strs = []
        for e in edu[:_cap("education")]:
            line = f"{_rid(e)}{e['degree']} — {e['institution']} ({e.get('year_completed', '?')})"
            desc = (e.get('description') or '').strip()
            if desc:
                line += f" — {_cut(desc, 100)}"
            edu_strs.append(line)
        parts.append(f"Uddannelse: {'; '.join(edu_strs)}{_more(len(edu), 'education')}")

    courses = profile_data.get("completed_courses", [])
    if courses:
        course_strs = [f"{_rid(c)}{c['title']} ({c['vendor']})" + (f", {c['completed_date']}" if full and c.get("completed_date") else "")
                       for c in courses[:_cap("courses")]]
        parts.append(f"Gennemførte kurser: {', '.join(course_strs)}{_more(len(courses), 'courses')}")

    certs = profile_data.get("certifications", [])
    if certs:
        cert_strs = []
        for c in certs[:_cap("certifications")]:
            s = _rid(c) + c["name"]
            if c.get("issuer"):
                s += f" ({c['issuer']})"
            if c.get("expiry_date"):
                s += f", udløber {c['expiry_date']}"
            cert_strs.append(s)
        parts.append(f"Certificeringer: {'; '.join(cert_strs)}{_more(len(certs), 'certifications')}")

    languages = profile_data.get("languages", [])
    if languages:
        lang_strs = [f"{_rid(l)}{l['language']} ({l['proficiency']})" for l in languages[:_cap("languages")]]
        parts.append(f"Sprog: {', '.join(lang_strs)}{_more(len(languages), 'languages')}")

    links = profile_data.get("portfolio_links", [])
    if links:
        link_strs = [f"{_rid(p)}{p.get('label') or p.get('url')}" for p in links[:_cap("links")]]
        parts.append(f"Portfolio/links: {'; '.join(link_strs)}{_more(len(links), 'links')}")

    # Active learning paths — so the profiler knows what plans the user is following
    paths = profile_data.get("learning_paths", [])
    active_paths = [p for p in paths if p.get("status") != "arkiveret"]
    if active_paths:
        path_strs = [p.get("title", "?") + (f" ({p['status']})" if p.get("status") else "")
                     for p in active_paths[:_cap("paths")]]
        parts.append(f"Læringsstier: {'; '.join(path_strs)}{_more(len(active_paths), 'paths')}")

    return "\n".join(parts) if parts else ""


# ── Conversation Persistence (logged-in users) ──

def save_conversation(username, session_id, messages, mode=None):
    """Save conversation messages to MySQL for session persistence."""
    import json as _json
    # Only save user + assistant messages (skip system/tool for size)
    saved = [m for m in messages if m.get("role") in ("user", "assistant") and m.get("content")]
    refresh_flask_mysql_connection(current_app.mysql)
    cur = current_app.mysql.connection.cursor()
    hist_mode = normalize_conversation_mode(mode) if mode else "chat"
    try:
        cur.execute(
            "INSERT INTO user_conversations (username, session_id, mode, messages) VALUES (%s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE session_id = VALUES(session_id), mode = VALUES(mode), messages = VALUES(messages)",
            (username, session_id, hist_mode, _json.dumps(saved, ensure_ascii=False))
        )
    except Exception:
        try:
            current_app.mysql.connection.rollback()
        except Exception:
            pass
        cur.execute(
            "INSERT INTO user_conversations (username, session_id, messages) VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE session_id = VALUES(session_id), messages = VALUES(messages)",
            (username, session_id, _json.dumps(saved, ensure_ascii=False))
        )
    current_app.mysql.connection.commit()
    cur.close()


def load_conversation(username, mode=None):
    """Load saved conversation for a logged-in user.
    If mode is specified, ensures the loaded conversation matches the desired mode;
    otherwise falls back to load_latest_conversation_by_mode().
    Returns dict or None.
    """
    import json as _json
    target_mode = normalize_conversation_mode(mode) if mode else None
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    row = None
    try:
        cur.execute("SELECT session_id, mode, messages, updated_at FROM user_conversations WHERE username = %s", (username,))
        row = cur.fetchone()
    except Exception:
        try:
            cur.execute("SELECT session_id, messages, updated_at FROM user_conversations WHERE username = %s", (username,))
            row = cur.fetchone()
            if row:
                row["mode"] = "chat"
        except Exception:
            row = None
    cur.close()

    if target_mode:
        current_mode = normalize_conversation_mode(row.get("mode")) if (row and row.get("mode")) else None
        if not row or current_mode != target_mode:
            latest = load_latest_conversation_by_mode(username, target_mode)
            if latest:
                return latest

    if not row or not row.get("messages"):
        return None
    try:
        msgs = _json.loads(row["messages"]) if isinstance(row["messages"], str) else row["messages"]
    except (_json.JSONDecodeError, TypeError):
        return None
    return {
        "session_id": row["session_id"],
        "mode": normalize_conversation_mode(row.get("mode")),
        "messages": msgs,
        "updated_at": row["updated_at"]
    }


def clear_conversation(username):
    """Clear saved conversation for a logged-in user (new conversation)."""
    cur = current_app.mysql.connection.cursor()
    cur.execute("DELETE FROM user_conversations WHERE username = %s", (username,))
    current_app.mysql.connection.commit()
    cur.close()


# ── Cross-session rolling summary (logged-in users) ──
# Mirrors the anonymous-profile `conversation_summary` so memory survives session
# boundaries for logged-in users too — not just the verbatim last messages.

def save_conversation_summary(username, session_id, summary_text):
    """Persist a rolling conversation summary for a logged-in user.

    Upserts on the user_conversations row (PK = username). session_id keeps the
    row's NOT NULL constraint satisfied when no conversation row exists yet; if a
    row already exists, the session_id is refreshed and the existing messages are
    left untouched. The summary is capped to keep the column small. Returns True
    on success, False if there was nothing to store.
    """
    text = (summary_text or "").strip()
    if not text:
        return False
    text = text[:4000]  # cap — the summary is a compact recap, not a transcript
    # Best-effort, like save_conversation_history: a rolling-summary persistence
    # failure must never raise into the SSE turn that triggered it.
    try:
        refresh_flask_mysql_connection(current_app.mysql)
        cur = current_app.mysql.connection.cursor()
        cur.execute(
            "INSERT INTO user_conversations (username, session_id, summary) VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE session_id = VALUES(session_id), summary = VALUES(summary)",
            (username, session_id or "", text)
        )
        current_app.mysql.connection.commit()
        cur.close()
        return True
    except Exception:
        return False


def load_conversation_summary(username):
    """Load the rolling cross-session summary for a logged-in user (or "")."""
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    try:
        cur.execute("SELECT summary FROM user_conversations WHERE username = %s", (username,))
        row = cur.fetchone()
    except Exception:
        # Column may not exist yet on a not-yet-migrated table — degrade to "".
        cur.close()
        return ""
    cur.close()
    if not row:
        return ""
    return (row.get("summary") or "").strip()


# ── Conversation History (multi-session) ──

# Auto-seeded profiler / welcome prompts. Skipping these as titles keeps the
# sidebar readable instead of a wall of "Hjælp mig med at gøre min profil…".
_CANNED_TITLE_PREFIXES = (
    "hjælp mig med at gøre min profil komplet",
    "start profiler",
    "start profilsamtalen",
    "fortsæt profilsamtalen",
    "fortsæt profileringen",
    "fortsæt hvor vi slap",
)


def normalize_conversation_mode(mode):
    """Map /ask mode values onto the two sidebar surfaces: chat | profiler."""
    m = (mode or "").strip().lower()
    if m in ("profiler", "profile"):
        return "profiler"
    return "chat"


def _is_canned_title_source(text):
    t = (text or "").strip().lower()
    return any(t.startswith(p) for p in _CANNED_TITLE_PREFIXES)


def _extract_title(messages, max_len=60, mode="chat"):
    """Extract a title from the first meaningful user message."""
    saw_profiler_seed = False
    for m in messages:
        if m.get("role") == "user" and m.get("content"):
            text = m["content"].strip()
            if _is_canned_title_source(text):
                saw_profiler_seed = True
                continue
            if len(text) > max_len:
                clipped = text[:max_len].rsplit(" ", 1)[0]
                return (clipped or text[:max_len]) + "..."
            return text
    if mode == "profiler" or saw_profiler_seed:
        return "Profilsamtale"
    return "Ny samtale"


def _row_id(row):
    """id from a dict or sequence cursor row."""
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get("id")
    try:
        return row[0]
    except Exception:
        return None


def save_conversation_history(username, session_id, messages, mode=None):
    """Save or update a conversation in the history table.

    ``mode`` is the last AI surface the turn ran on (``chat`` or ``profiler``).
    On insert it is stored; on update it is refreshed when provided so the
    sidebar badge follows the tool the user actually used last. A missing
    ``mode`` column (pre-migration) is tolerated — the save still lands.
    """
    import json as _json
    saved = [m for m in messages if m.get("role") in ("user", "assistant") and m.get("content")]
    if not saved:
        return
    hist_mode = normalize_conversation_mode(mode) if mode else None
    title = _extract_title(saved, mode=hist_mode or "chat")
    payload = _json.dumps(saved, ensure_ascii=False)
    try:
        current_app.mysql.connection.ping(True)
    except Exception:
        pass
    cur = current_app.mysql.connection.cursor()
    # Check if this session already exists
    cur.execute("SELECT id FROM conversation_history WHERE username = %s AND session_id = %s", (username, session_id))
    row = cur.fetchone()
    rid = _row_id(row)
    try:
        if rid:
            if hist_mode:
                try:
                    cur.execute(
                        "UPDATE conversation_history SET messages = %s, title = %s, mode = %s WHERE id = %s",
                        (payload, title, hist_mode, rid),
                    )
                except Exception:
                    current_app.mysql.connection.rollback()
                    cur.execute(
                        "UPDATE conversation_history SET messages = %s, title = %s WHERE id = %s",
                        (payload, title, rid),
                    )
            else:
                cur.execute(
                    "UPDATE conversation_history SET messages = %s, title = %s WHERE id = %s",
                    (payload, title, rid),
                )
        else:
            try:
                cur.execute(
                    "INSERT INTO conversation_history (username, session_id, title, mode, messages) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (username, session_id, title, hist_mode or "chat", payload),
                )
            except Exception:
                current_app.mysql.connection.rollback()
                cur.execute(
                    "INSERT INTO conversation_history (username, session_id, title, messages) VALUES (%s, %s, %s, %s)",
                    (username, session_id, title, payload),
                )
        current_app.mysql.connection.commit()
    finally:
        cur.close()


def list_conversations(username, limit=30):
    """List conversation history for a user, newest first."""
    try:
        current_app.mysql.connection.ping(True)
    except Exception:
        pass
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    rows = []
    try:
        cur.execute(
            "SELECT id, session_id, title, mode, created_at, updated_at FROM conversation_history "
            "WHERE username = %s AND mode <> 'hr' ORDER BY updated_at DESC LIMIT %s",
            (username, limit)
        )
        rows = list(cur.fetchall() or [])
    except Exception:
        current_app.mysql.connection.rollback()
        cur.execute(
            "SELECT id, session_id, title, created_at, updated_at FROM conversation_history "
            "WHERE username = %s ORDER BY updated_at DESC LIMIT %s",
            (username, limit)
        )
        rows = list(cur.fetchall() or [])
        for r in rows:
            r["mode"] = "chat"
    cur.close()
    for r in rows:
        r["mode"] = normalize_conversation_mode(r.get("mode"))
    return rows


def find_conversation_by_session(username, session_id):
    """Look up the history row for an active session. Returns dict or None."""
    if not username or not session_id:
        return None
    try:
        current_app.mysql.connection.ping(True)
    except Exception:
        pass
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    row = None
    try:
        cur.execute(
            "SELECT id, session_id, title, mode, updated_at FROM conversation_history "
            "WHERE username = %s AND session_id = %s LIMIT 1",
            (username, session_id),
        )
        row = cur.fetchone()
    except Exception:
        current_app.mysql.connection.rollback()
        try:
            cur.execute(
                "SELECT id, session_id, title, updated_at FROM conversation_history "
                "WHERE username = %s AND session_id = %s LIMIT 1",
                (username, session_id),
            )
            row = cur.fetchone()
        except Exception:
            row = None
    cur.close()
    if not row:
        return None
    row["mode"] = normalize_conversation_mode(row.get("mode"))
    return row


def load_latest_conversation_by_mode(username, mode="chat"):
    """Load the most recent conversation from conversation_history for a specific mode."""
    import json as _json
    if not username:
        return None
    norm_mode = normalize_conversation_mode(mode)
    try:
        current_app.mysql.connection.ping(True)
    except Exception:
        pass
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    row = None
    try:
        cur.execute(
            "SELECT id, session_id, title, mode, messages, updated_at FROM conversation_history "
            "WHERE username = %s AND mode = %s ORDER BY updated_at DESC LIMIT 1",
            (username, norm_mode),
        )
        row = cur.fetchone()
    except Exception:
        try:
            current_app.mysql.connection.rollback()
        except Exception:
            pass
        row = None
    cur.close()
    if not row or not row.get("messages"):
        return None
    try:
        msgs = _json.loads(row["messages"]) if isinstance(row["messages"], str) else row["messages"]
    except (_json.JSONDecodeError, TypeError):
        return None
    return {
        "id": row.get("id"),
        "session_id": row["session_id"],
        "title": row.get("title"),
        "mode": normalize_conversation_mode(row.get("mode")),
        "messages": msgs,
        "updated_at": row.get("updated_at")
    }


def load_conversation_by_id(username, conv_id):
    """Load a specific conversation by its ID."""
    import json as _json
    # Ensure connection is alive
    try:
        current_app.mysql.connection.ping(True)
    except Exception:
        pass
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    row = None
    try:
        cur.execute(
            "SELECT id, session_id, title, mode, messages, updated_at FROM conversation_history "
            "WHERE id = %s AND username = %s",
            (conv_id, username)
        )
        row = cur.fetchone()
    except Exception:
        current_app.mysql.connection.rollback()
        cur.execute(
            "SELECT id, session_id, title, messages, updated_at FROM conversation_history "
            "WHERE id = %s AND username = %s",
            (conv_id, username)
        )
        row = cur.fetchone()
    cur.close()
    if not row:
        print(f"[load_conversation_by_id] No row found for id={conv_id}, user={username}")
        return None
    row["mode"] = normalize_conversation_mode(row.get("mode"))
    if not row.get("messages"):
        print(f"[load_conversation_by_id] Empty messages for id={conv_id}")
        # Return with empty messages instead of None so it doesn't 404
        row["messages"] = []
        return row
    try:
        row["messages"] = _json.loads(row["messages"])
    except Exception as e:
        print(f"[load_conversation_by_id] JSON parse error for id={conv_id}: {e}")
        row["messages"] = []
    return row


def delete_conversation(username, conv_id):
    """Remove the transcript, its artifacts and every derived recall source."""
    conn = current_app.mysql.connection
    cur = conn.cursor(MySQLdb.cursors.DictCursor)
    try:
        cur.execute('SELECT session_id,mode FROM conversation_history WHERE id=%s AND username=%s', (conv_id, username))
        row = cur.fetchone()
        if not row:
            return False
        sid = row['session_id']
        from conversation_privacy import mark_deleted
        mark_deleted(username, sid)
        from app1 import memory_store
        memory_store.erase_subject(session_id=sid)
        from app1.user_knowledge import _source_id
        cur.execute("DELETE FROM user_knowledge WHERE username=%s AND source_type='conversation' AND source_id=%s", (username,_source_id('',sid)))
        # A rolling digest mixes several sources; clearing it avoids retaining a
        # deleted contribution. Remaining transcripts can be summarized again.
        cur.execute('DELETE FROM user_conversation_summaries WHERE username=%s', (username,))
        cur.execute('UPDATE user_conversations SET summary=NULL WHERE username=%s', (username,))
        cur.execute('DELETE FROM user_active_sessions WHERE username=%s AND session_id=%s', (username,sid))
        cur.execute("DELETE FROM ai_actions WHERE username=%s AND session_id=%s AND kind<>'tombstone'", (username,sid))
        cur.execute('DELETE FROM conversation_history WHERE id=%s AND username=%s', (conv_id,username))
        conn.commit()
        from app1 import _drop_session_memory
        _drop_session_memory(sid)
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


# ── Heartbeat check-ins (profile_checkins.py) ──
# A weekly job queues short, reasoned follow-ups; the assistant sees the open ones
# at the start of a conversation and takes them up only if they fit. ``kind='optout'``
# is the person's own "no more check-ins" switch and blocks every other row.

CHECKIN_MAX_ASKS = 3          # asked this many times without an answer -> stop
CHECKIN_COOLDOWN_DAYS = 3     # an asked item is not shown again sooner than this
CHECKIN_TTL_DAYS = 28         # an unanswered item expires after this
CHECKIN_REARM_DAYS = 90       # a resolved item may be queued again after this

_CHECKIN_OUTCOMES = ("answered", "dismissed")


def checkins_muted(username):
    cur = current_app.mysql.connection.cursor()
    cur.execute("SELECT 1 FROM user_profile_checkins WHERE username = %s AND kind = 'optout' LIMIT 1", (username,))
    row = cur.fetchone()
    cur.close()
    return bool(row)


def set_checkins_muted(username, muted):
    cur = current_app.mysql.connection.cursor()
    if muted:
        cur.execute(
            "INSERT INTO user_profile_checkins (username, kind, ref, topic, status, resolved_at) "
            "VALUES (%s, 'optout', 'all', 'Ingen check-ins', 'dismissed', NOW()) "
            "ON DUPLICATE KEY UPDATE status = 'dismissed'",
            (username,),
        )
    else:
        cur.execute("DELETE FROM user_profile_checkins WHERE username = %s AND kind = 'optout'", (username,))
    current_app.mysql.connection.commit()
    cur.close()
    return True


def add_checkin(username, kind, ref, topic, reason=None):
    """Queue one check-in. Idempotent per (username, kind, ref): an item that is
    still open is left alone, a resolved one is re-armed only after
    CHECKIN_REARM_DAYS. Returns True when a new row was queued or re-armed."""
    kind = (kind or "").strip()[:30]
    ref = (ref or "").strip().lower()[:120]
    topic = (topic or "").strip()[:255]
    if not (username and kind and topic) or kind == "optout":
        return False
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "INSERT INTO user_profile_checkins (username, kind, ref, topic, reason) VALUES (%s, %s, %s, %s, %s) "
        "ON DUPLICATE KEY UPDATE "
        "ask_count = IF(status IN ('answered','dismissed') AND resolved_at < NOW() - INTERVAL %s DAY, 0, ask_count), "
        "status = IF(status IN ('answered','dismissed') AND resolved_at < NOW() - INTERVAL %s DAY, 'pending', status), "
        "topic = VALUES(topic), reason = VALUES(reason)",
        (username, kind, ref, topic, (reason or "").strip()[:500] or None, CHECKIN_REARM_DAYS, CHECKIN_REARM_DAYS),
    )
    changed = cur.rowcount > 0
    current_app.mysql.connection.commit()
    cur.close()
    return changed


def open_checkin_count(username):
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "SELECT COUNT(*) FROM user_profile_checkins WHERE username = %s AND kind <> 'optout' "
        "AND status IN ('pending','asked') AND created_at > NOW() - INTERVAL %s DAY",
        (username, CHECKIN_TTL_DAYS),
    )
    row = cur.fetchone()
    cur.close()
    if row is None:
        return 0
    return int(row["COUNT(*)"] if isinstance(row, dict) else row[0])


def get_pending_checkins(username, limit=2):
    """Open items that may be shown now: not muted, not expired, asked fewer than
    CHECKIN_MAX_ASKS times and not within the cooldown. Least-asked first."""
    if checkins_muted(username):
        return []
    cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
    cur.execute(
        "SELECT id, kind, ref, topic, reason, status, ask_count FROM user_profile_checkins "
        "WHERE username = %s AND kind <> 'optout' AND status IN ('pending','asked') "
        "AND ask_count < %s AND created_at > NOW() - INTERVAL %s DAY "
        "AND (asked_at IS NULL OR asked_at < NOW() - INTERVAL %s DAY) "
        "ORDER BY ask_count ASC, id ASC LIMIT %s",
        (username, CHECKIN_MAX_ASKS, CHECKIN_TTL_DAYS, CHECKIN_COOLDOWN_DAYS, int(limit)),
    )
    rows = cur.fetchall()
    cur.close()
    return list(rows)


def mark_checkins_asked(username, ids):
    ids = [int(i) for i in ids or []]
    if not ids:
        return 0
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "UPDATE user_profile_checkins SET status = 'asked', ask_count = ask_count + 1, asked_at = NOW() "
        "WHERE username = %s AND status IN ('pending','asked') AND id IN (" + ",".join(["%s"] * len(ids)) + ")",
        (username, *ids),
    )
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected


def resolve_checkin(username, checkin_id, outcome):
    """Close one of the user's own check-ins (answered | dismissed)."""
    if outcome not in _CHECKIN_OUTCOMES:
        return False
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "UPDATE user_profile_checkins SET status = %s, resolved_at = NOW() "
        "WHERE username = %s AND id = %s AND kind <> 'optout' AND status IN ('pending','asked')",
        (outcome, username, int(checkin_id)),
    )
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected > 0


def resolve_checkins_for(username, kind, ref, outcome="answered"):
    """Close the open check-in about ``ref`` (e.g. the course a person just
    reported on) so the assistant does not ask again."""
    if outcome not in _CHECKIN_OUTCOMES:
        return 0
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "UPDATE user_profile_checkins SET status = %s, resolved_at = NOW() "
        "WHERE username = %s AND kind = %s AND ref = %s AND status IN ('pending','asked')",
        (outcome, username, kind, (ref or "").strip().lower()[:120]),
    )
    affected = cur.rowcount
    current_app.mysql.connection.commit()
    cur.close()
    return affected


def active_assistant_users(limit=500, days=90):
    """People who used the assistant recently (the heartbeat's audience)."""
    cur = current_app.mysql.connection.cursor()
    cur.execute(
        "SELECT DISTINCT username FROM conversation_history "
        "WHERE updated_at > NOW() - INTERVAL %s DAY AND username <> '' LIMIT %s",
        (int(days), int(limit)),
    )
    rows = cur.fetchall()
    cur.close()
    return [(r["username"] if isinstance(r, dict) else r[0]) for r in rows]
