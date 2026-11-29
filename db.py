"""
SQLite database module for Ochobot.
Replaces JSON file storage with atomic, crash-safe SQLite database.

Features:
- Atomic writes (SQLite transactions)
- Concurrent access via WAL mode
- Thread-safe connection handling
- Automatic schema migrations
"""
import os
import sqlite3
import json
import logging
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Optional, Dict, List, Any, Tuple, cast

logger = logging.getLogger(__name__)

# Database file location - in data/ folder for cleaner organization
import os as _os
_DATA_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), 'data')
DB_FILE = _os.path.join(_DATA_DIR, 'ochobot.db')

# Default notification settings for new users
# notif_crypto tidak ada di sini lagi: notifikasi crypto dipecah per arah
# (notif_crypto_long / notif_crypto_short). Kolomnya di DB tetap ada -
# dipakai migrasi data satu kali dan file JSON lama - tapi tidak lagi
# jadi pengaturan yang dibaca bot.
DEFAULT_NOTIFICATIONS = {
    'notif_saham': True,
    'notif_bsjp': False,
    'notif_morning': False,
    'notif_alert_favorit': False,
    # Notifikasi crypto dipecah per arah. User pilih sendiri mau dapat
    # rekomendasi beli (LONG), rekomendasi jual (SHORT), atau keduanya.
    # Mati default untuk keduanya - notifikasi yang tidak diminta user
    # cuma menambah kebisingan.
    'notif_crypto_long': False,
    'notif_crypto_short': False,
}


def normalize_signal_direction(value: str | None,
                              signal_type: str | None = None) -> str:
    """Normalisasi arah sinyal jadi 'LONG' atau 'SHORT'.

    Loop TP/SL menentukan arah dari `direction == 'SHORT'`. Nilai yang
    benar ('LONG'/'SHORT') disimpan di extra_data. Tapi kalau sinyal
    ditulis ulang oleh auto-save dari state yang salah, isinya bisa
    'BUY'/'SELL'/'REVERSAL' - itu nilai signal_type, bukan arah.

    Kalau arah jadi salah, sinyal SHORT diperlakukan sebagai LONG:
    TP/SL-nya terbalik (TP1 kena saat harga naik, SL tidak pernah kena)
    dan notifikasinya jadi ngawur.
    """
    v = (value or '').upper()
    if v in ('LONG', 'SHORT'):
        return v
    if v == 'SELL':
        return 'SHORT'
    st = (signal_type or '').upper()
    if st == 'SELL':
        return 'SHORT'
    return 'LONG'


class Database:
    """SQLite database wrapper with thread-safe operations."""

    def __init__(self, db_path: str = DB_FILE):
        self.db_path = db_path
        self._local = threading.local()
        self._init_lock = threading.Lock()
        self._initialized = False

    @contextmanager
    def _get_conn(self):
        """Get thread-local connection."""
        if not hasattr(self._local, 'conn') or self._local.conn is None:
            self._local.conn = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,  # autocommit mode
                check_same_thread=False
            )
            self._local.conn.row_factory = sqlite3.Row
            # Enable WAL mode for concurrent reads
            self._local.conn.execute("PRAGMA journal_mode=WAL")
            self._local.conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        yield self._local.conn

    def checkpoint(self):
        """Truncate WAL file by checkpointing.

        Safe to call while the database is in use. Runs every ~5 min via
        the cleanup_caches job to keep the WAL file small on disk.
        """
        with self._get_conn() as conn:
            # PASSIVE: don't block writers; TRUNCATE: shrink WAL file to 0
            result = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            logger.debug(f"WAL checkpoint: frames={result[0]}, checkpointed={result[1]}")

    def prune_signal_history(self, keep_days: int = 90) -> int:
        """Hapus baris sinyal lama yang sudah tutup.

        Tiap sinyal sekarang punya barisnya sendiri (bukan satu baris per
        aset), jadi tabel `signals` tumbuh terus - dulu tidak, karena
        sinyal baru menimpa baris lama. Baris yang sudah tutup dan sudah
        lebih dari `keep_days` dihapus; baris yang masih dipantau
        ('open'/'tp1'/'tp2') tidak boleh disentuh, karena job TP/SL masih
        membacanya.

        Return: jumlah baris yang dihapus.
        """
        self.initialize()
        from datetime import datetime, timezone, timedelta
        # Formatnya sama dengan CURRENT_TIMESTAMP SQLite ('YYYY-MM-DD
        # HH:MM:SS', UTC) supaya perbandingan string-nya benar.
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)
                  ).strftime('%Y-%m-%d %H:%M:%S')
        with self._get_conn() as conn:
            cursor = conn.execute(
                "DELETE FROM signals WHERE outcome IS NOT NULL "
                "AND outcome NOT IN ('open', 'tp1', 'tp2') "
                "AND created_at < ?", (cutoff,))
            return int(cursor.rowcount or 0)

    def vacuum(self):
        """Reclaim unused database pages.

        More expensive than checkpoint — rewrites the entire DB file.
        Only called manually or monthly; not in the regular cleanup loop.
        """
        with self._get_conn() as conn:
            conn.execute("VACUUM")
            logger.info("Database VACUUM completed")

    def initialize(self):
        """Create tables if they don't exist."""
        with self._init_lock:
            if self._initialized:
                return
            self._initialized = True
            self._create_tables()

    def _migrate_signals_table(self):
        """Add outcome tracking + active signal columns to signals table (safe for existing data)."""
        new_columns = [
            ('outcome', 'TEXT'),
            ('tp1_hit_at', 'TEXT'),
            ('tp2_hit_at', 'TEXT'),
            ('tp3_hit_at', 'TEXT'),
            ('sl_hit_at', 'TEXT'),
            ('closed_at', 'TEXT'),
            ('closed_price', 'REAL'),
            # Active signal persistence
            ('name', 'TEXT'),
            ('tp1', 'REAL'),
            ('tp2', 'REAL'),
            ('tp3', 'REAL'),
        ]
        with self._get_conn() as conn:
            for col_name, col_type in new_columns:
                try:
                    conn.execute(f"ALTER TABLE signals ADD COLUMN {col_name} {col_type}")
                    logger.info(f"[DB] Added column signals.{col_name}")
                except sqlite3.OperationalError as e:
                    if 'duplicate column name' in str(e).lower():
                        pass  # Already exists (new installs)
                    else:
                        raise  # Real error

    def _migrate_user_settings(self):
        """Add timeframe column to users and target_price column to favorites.

        Both columns are nullable / have defaults so existing rows are safe.
        Idempotent — re-running on a migrated DB is a no-op.
        """
        new_columns = [
            ('users', 'timeframe', "TEXT DEFAULT '5'"),
            ('favorites', 'target_price', 'REAL'),
            # Notifikasi crypto dipecah per arah (LONG / SHORT).
            ('users', 'notif_crypto_long', 'INTEGER DEFAULT 0'),
            ('users', 'notif_crypto_short', 'INTEGER DEFAULT 0'),
        ]
        added: list[tuple[str, str]] = []
        with self._get_conn() as conn:
            for table, col_name, col_type in new_columns:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
                    logger.info(f"[DB] Added column {table}.{col_name}")
                    added.append((table, col_name))
                except sqlite3.OperationalError as e:
                    if 'duplicate column name' in str(e).lower():
                        pass  # Already exists
                    else:
                        raise

            # Migrasi data ini jalan sekali saja, tepat waktu kolom
            # barunya dibuat. User yang punya notif_crypto=1 dialihkan ke
            # notif_crypto_long, jadi
            # rekomendasi beli yang mereka terima selama ini tidak hilang.
            # Sinyal SHORT tetap opt-in: rekomendasi jual cuma relevan buat
            # yang memang bisa short / sudah pegang posisi.
            if any(t == 'users' and c == 'notif_crypto_long' for t, c in added):
                conn.execute(
                    "UPDATE users SET notif_crypto_long = notif_crypto "
                    "WHERE notif_crypto = 1")
                logger.info("[DB] Notifikasi crypto long diwarisi dari "
                            "notif_crypto untuk user yang sudah ada")

    def _fix_signals_asset_type(self):
        """Fix asset_type for existing signals. Bug: save_user_data() used val.get('asset_type')
        but signal dict has 'type' key, not 'asset_type'. All signals were stored as 'stock'
        regardless of whether they're stock or crypto. Fix based on key prefix.
        """
        with self._get_conn() as conn:
            for prefix, target_type in [('CRYPTO_', 'crypto'), ('STOCK_', 'stock')]:
                cursor = conn.execute(
                    f"UPDATE signals SET asset_type = ? WHERE key LIKE ? AND asset_type != ?",
                    (target_type, f'{prefix}%', target_type)
                )
                if cursor.rowcount > 0:
                    logger.info(f"[DB] Fixed {cursor.rowcount} {target_type} signals (asset_type was wrong)")

    def _create_tables(self):
        """Create all required tables."""
        with self._get_conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    timeframe TEXT DEFAULT '5',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    notif_saham INTEGER DEFAULT 1,
                    -- Legacy: digantikan notif_crypto_long/short. Disimpan
                    -- untuk migrasi data lama, tidak jadi setting aktif.
                    notif_crypto INTEGER DEFAULT 0,
                    notif_bsjp INTEGER DEFAULT 0,
                    notif_morning INTEGER DEFAULT 0,
                    notif_alert_favorit INTEGER DEFAULT 0,
                    notif_crypto_long INTEGER DEFAULT 0,
                    notif_crypto_short INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS favorites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    ticker TEXT NOT NULL,
                    asset_type TEXT NOT NULL DEFAULT 'stock',
                    target_price REAL,
                    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, ticker),
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_favorites_user ON favorites(user_id);

                CREATE TABLE IF NOT EXISTS portfolio (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    ticker TEXT NOT NULL,
                    buy_price REAL NOT NULL,
                    lot INTEGER NOT NULL,
                    buy_date TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    sold INTEGER DEFAULT 0,
                    sell_price REAL,
                    sell_date TEXT,
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_portfolio_user ON portfolio(user_id);

                -- Sinyal disimpan satu baris per (ticker, user): key-nya
                -- "<TICKER>_<user_id>" dan ditulis ulang dengan INSERT OR
                -- REPLACE. Jadi jumlah barisnya terbatas jumlah ticker yang
                -- pernah dapat sinyal - bukan jumlah sinyalnya. Baris lama
                -- yang tertimpa masih bisa dibaca dari snapshot harian
                -- (utils/db_snapshot.py).
                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT UNIQUE NOT NULL,
                    ticker TEXT NOT NULL,
                    name TEXT,
                    asset_type TEXT NOT NULL,
                    signal_type TEXT NOT NULL,
                    price REAL,
                    tp1 REAL,
                    tp2 REAL,
                    tp3 REAL,
                    target_price REAL,
                    stop_loss REAL,
                    score REAL,
                    quality TEXT,
                    reason TEXT,
                    extra_data TEXT,
                    outcome TEXT,
                    tp1_hit_at TEXT,
                    tp2_hit_at TEXT,
                    tp3_hit_at TEXT,
                    sl_hit_at TEXT,
                    closed_at TEXT,
                    closed_price REAL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_signals_ticker ON signals(ticker);
                CREATE INDEX IF NOT EXISTS idx_signals_created ON signals(created_at);
                -- Tiap sinyal punya barisnya sendiri (riwayat), jadi
                -- queries yang memfilter per pasar jadi perlu index:
                -- tanpa ini /stats scan seluruh tabel.
                CREATE INDEX IF NOT EXISTS idx_signals_asset_type ON signals(asset_type);
                CREATE INDEX IF NOT EXISTS idx_signals_outcome ON signals(outcome);

                CREATE TABLE IF NOT EXISTS price_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    ticker TEXT NOT NULL,
                    target_price REAL NOT NULL,
                    alert_type TEXT NOT NULL DEFAULT 'buy',
                    triggered INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_alerts_user ON price_alerts(user_id);
                CREATE INDEX IF NOT EXISTS idx_alerts_ticker ON price_alerts(ticker);

                CREATE TABLE IF NOT EXISTS notification_markers (
                    marker_type TEXT PRIMARY KEY,
                    sent_date TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)
            # Migration: add outcome columns to existing signals table
            self._migrate_signals_table()
            # Migration: add timeframe + favorites.target_price for older DBs
            self._migrate_user_settings()
            # Migration: fix asset_type from old bug where all signals were 'stock'
            self._fix_signals_asset_type()

    # === USER OPERATIONS ===

    def get_user(self, user_id: int) -> Optional[Dict]:
        """Get user by ID."""
        self.initialize()
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return None
            return dict(row)

    def upsert_user(self, user_id: int, username: str | None = None,
                    first_name: str | None = None,
                    timeframe: str | None = None) -> Dict:
        """Create or update user, returns the user dict.

        Only non-None fields are written on UPDATE, so partial updates
        (e.g. just timeframe) don't clobber other columns.
        """
        self.initialize()
        with self._get_conn() as conn:
            existing = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    """INSERT INTO users
                       (user_id, username, first_name, timeframe)
                       VALUES (?, ?, ?, ?)""",
                    (user_id, username, first_name, timeframe or '5')
                )
            else:
                # Build dynamic UPDATE — only set columns that were passed in
                sets = ['updated_at = CURRENT_TIMESTAMP']
                values: list = []
                if username is not None:
                    sets.append('username = ?'); values.append(username)
                if first_name is not None:
                    sets.append('first_name = ?'); values.append(first_name)
                if timeframe is not None:
                    sets.append('timeframe = ?'); values.append(timeframe)
                values.append(user_id)
                conn.execute(
                    f"UPDATE users SET {', '.join(sets)} WHERE user_id = ?",
                    values
                )
            row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            return dict(row)

    def update_notifications(self, user_id: int, **kwargs) -> bool:
        """Update notification settings for a user."""
        self.initialize()
        if not kwargs:
            return False
        # Whitelist allowed columns
        allowed = {'notif_saham', 'notif_crypto', 'notif_bsjp',
                   'notif_morning', 'notif_alert_favorit',
                   'notif_crypto_long', 'notif_crypto_short'}
        sets = []
        values = []
        for key, val in kwargs.items():
            if key in allowed:
                sets.append(f"{key} = ?")
                values.append(1 if val else 0)
        if not sets:
            return False
        values.append(user_id)
        with self._get_conn() as conn:
            conn.execute(
                f"UPDATE users SET {', '.join(sets)}, "
                f"updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                values
            )
        return True

    def get_all_users_with_notif(self, notif_key: str) -> List[Dict]:
        """Get all users with a specific notification enabled."""
        self.initialize()
        if notif_key not in DEFAULT_NOTIFICATIONS:
            return []
        with self._get_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM users WHERE {notif_key} = 1"
            ).fetchall()
            return [dict(r) for r in rows]

    # === FAVORITES OPERATIONS ===

    def add_favorite(self, user_id: int, ticker: str,
                     asset_type: str = 'stock',
                     target_price: float | None = None) -> bool:
        """Add a favorite for a user. Returns False if already exists."""
        self.initialize()
        with self._get_conn() as conn:
            try:
                conn.execute(
                    """INSERT INTO favorites (user_id, ticker, asset_type, target_price)
                       VALUES (?, ?, ?, ?)""",
                    (user_id, ticker.upper(), asset_type, target_price)
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def remove_favorite(self, user_id: int, ticker: str,
                        asset_type: str = 'stock') -> bool:
        """Remove a favorite. Returns True if a row was deleted."""
        self.initialize()
        with self._get_conn() as conn:
            cursor = conn.execute(
                """DELETE FROM favorites
                   WHERE user_id = ? AND ticker = ? AND asset_type = ?""",
                (user_id, ticker.upper(), asset_type)
            )
            return cast(int, cursor.rowcount) > 0

    def replace_user_favorites(self, user_id: int,
                                targets: dict, asset_type: str = 'stock') -> None:
        """Replace all favorites for a user with the given ticker→target map.

        Used by save_user_data() to sync the in-memory favorit dict with DB.
        Tickers whose target_price is None are stored with target_price=NULL
        (still considered "favorited" but no target).
        """
        self.initialize()
        with self._get_conn() as conn:
            # Delete existing favorites for this user + asset_type
            conn.execute(
                """DELETE FROM favorites
                   WHERE user_id = ? AND asset_type = ?""",
                (user_id, asset_type)
            )
            # Insert new ones
            for ticker, target in targets.items():
                conn.execute(
                    """INSERT INTO favorites (user_id, ticker, asset_type, target_price)
                       VALUES (?, ?, ?, ?)""",
                    (user_id, ticker.upper(), asset_type, target)
                )  # Already exists

    def get_favorites(self, user_id: int) -> List[Dict]:
        """Get all favorites for a user."""
        self.initialize()
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM favorites WHERE user_id = ? ORDER BY added_at DESC",
                (user_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    # === PORTFOLIO OPERATIONS ===

    def add_portfolio_entry(self, user_id: int, ticker: str,
                            buy_price: float, lot: int) -> int:
        """Add a portfolio entry, returns the entry ID."""
        self.initialize()
        with self._get_conn() as conn:
            cursor = conn.execute(
                """INSERT INTO portfolio (user_id, ticker, buy_price, lot)
                   VALUES (?, ?, ?, ?)""",
                (user_id, ticker.upper(), buy_price, lot)
            )
            return cast(int, cursor.lastrowid)

    def get_portfolio(self, user_id: int, include_sold: bool = False) -> List[Dict]:
        """Get portfolio entries for a user."""
        self.initialize()
        with self._get_conn() as conn:
            if include_sold:
                rows = conn.execute(
                    """SELECT * FROM portfolio WHERE user_id = ?
                       ORDER BY buy_date DESC""",
                    (user_id,)
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM portfolio WHERE user_id = ? AND sold = 0
                       ORDER BY buy_date DESC""",
                    (user_id,)
                ).fetchall()
            return [dict(r) for r in rows]

    def sell_portfolio_entry(self, entry_id: int, sell_price: float) -> bool:
        """Mark a portfolio entry as sold."""
        self.initialize()
        with self._get_conn() as conn:
            cursor = conn.execute(
                """UPDATE portfolio SET sold = 1, sell_price = ?,
                   sell_date = CURRENT_TIMESTAMP WHERE id = ?""",
                (sell_price, entry_id)
            )
            return cast(int, cursor.rowcount) > 0

    # === SIGNAL OPERATIONS ===

    def save_signal(self, key: str, ticker: str, asset_type: str,
                    signal_type: str, price: float | None = None,
                    target_price: float | None = None, stop_loss: float | None = None,
                    score: float | None = None, quality: str | None = None,
                    reason: str | None = None, extra_data: dict | None = None,
                    name: str | None = None) -> bool:
        """Save or update a signal.

        `name` = nama aset yang ditampilkan (mis. "Jupiter" untuk JUP-USD).
        Kalau nilainya kosong, kolom yang sudah tersimpan tidak ditimpa.
        """
        self.initialize()
        extra_json = json.dumps(extra_data) if extra_data else None
        with self._get_conn() as conn:
            try:
                conn.execute(
                    """INSERT INTO signals
                       (key, ticker, name, asset_type, signal_type, price,
                        target_price, stop_loss, score, quality, reason,
                        extra_data)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (key, ticker.upper(), name or None, asset_type, signal_type, price,
                     target_price, stop_loss, score, quality, reason,
                     extra_json)
                )
                return True
            except sqlite3.IntegrityError:
                # Key exists, update it.
                # target_price pakai COALESCE: kalau nilai baru kosong
                # (mis. sinyal lama yang belum punya kolom TP), nilai yang
                # sudah tersimpan jangan dihapus.
                # name diperlakukan sama: auto-save yang tidak tahu nama
                # aset tidak boleh menghapus nama yang sudah tersimpan.
                # created_at sengaja tidak di-update: auto-save cuma menyalin
                # state sinyal yang sama ke DB, bukan membuat sinyal baru.
                # Kalau di-update, waktu pembuatan sinyal jadi hilang dan
                # snapshot harian tidak bisa membedakan sinyal lama dari
                # yang baru.
                conn.execute(
                    """UPDATE signals SET ticker = ?, asset_type = ?,
                       signal_type = ?, price = ?,
                       target_price = COALESCE(?, target_price),
                       stop_loss = ?, score = ?, quality = ?, reason = ?,
                       extra_data = ?,
                       name = COALESCE(NULLIF(?, ''), name)
                       WHERE key = ?""",
                    (ticker.upper(), asset_type, signal_type, price,
                     target_price, stop_loss, score, quality, reason,
                     extra_json, name or '', key)
                )
                return True

    def get_signal(self, key: str) -> Optional[Dict]:
        """Get a signal by key."""
        self.initialize()
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM signals WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            data = dict(row)
            if data.get('extra_data'):
                try:
                    data['extra_data'] = json.loads(data['extra_data'])
                except json.JSONDecodeError:
                    data['extra_data'] = None
            return data

    def update_signal_extra(self, key: str, extra: Dict | None) -> bool:
        """Gabung tambahan data ke extra_data sinyal yang sudah ada.

        Dipakai untuk menyimpan level SL yang sudah digeser ('sl_lock')
        begitu berubah. Kalau cuma disimpan di memori, restart sebelum
        auto-save berikutnya (tiap 5 menit) kehilangan lock itu - SL
        dihitung ulang dari harga terbaru dan bisa turun lagi, jadi
        profit yang sudah terkunci hilang.

        Data lama di extra_data (direction, atr, user_id, timeframe)
        tidak ditimpa - cuma digabung.
        """
        self.initialize()
        if not extra:
            return False
        import json
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT extra_data FROM signals WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return False
            current: Dict = {}
            if row['extra_data']:
                try:
                    current = json.loads(row['extra_data'])
                except Exception:
                    current = {}
            if not isinstance(current, dict):
                current = {}
            current.update(extra)
            conn.execute("UPDATE signals SET extra_data = ? WHERE key = ?",
                         (json.dumps(current), key))
            return True

    def get_all_signals(self) -> Dict[str, Dict]:
        """Get all signals as a dict keyed by signal key."""
        self.initialize()
        with self._get_conn() as conn:
            rows = conn.execute("SELECT * FROM signals").fetchall()
            result = {}
            for row in rows:
                data = dict(row)
                if data.get('extra_data'):
                    try:
                        data['extra_data'] = json.loads(data['extra_data'])
                    except json.JSONDecodeError:
                        data['extra_data'] = None
                result[data['key']] = data
            return result

    def delete_signal(self, key: str) -> bool:
        """Delete a signal by key."""
        self.initialize()
        with self._get_conn() as conn:
            cursor = conn.execute(
                "DELETE FROM signals WHERE key = ?", (key,)
            )
            return cast(int, cursor.rowcount) > 0

    def save_signal_outcome(self, key: str, outcome: str,
                            hit_at: str | None = None,
                            closed_price: float | None = None) -> bool:
        """Update signal outcome when TP/SL is hit.

        Args:
            key: Signal key (e.g. 'STOCK_BBCA')
            outcome: 'open', 'tp1', 'tp2', 'tp3', 'sl', 'invalid', atau
                'superseded' (posisi digantikan sinyal baru untuk aset
                yang sama - dicatat, tidak dipantau lagi)
                ('invalid' = sinyal ditutup tanpa notifikasi TP/SL: harga
                entry tidak bisa dipercaya, atau user mematikan notifikasi
                untuk sinyal short)
            hit_at: ISO datetime string when the outcome occurred
            closed_price: Price when signal was closed (TP3 or SL)
        """
        self.initialize()
        if not hit_at:
            from datetime import datetime, timezone, timedelta
            WIB = timezone(timedelta(hours=7))
            hit_at = datetime.now(WIB).isoformat()

        with self._get_conn() as conn:
            # Build dynamic UPDATE based on outcome
            col_map = {
                'tp1': 'tp1_hit_at',
                'tp2': 'tp2_hit_at',
                'tp3': 'tp3_hit_at',
                'sl': 'sl_hit_at',
                # Breakeven = SL yang sudah digeser ke entry, jadi SL tetap
                # yang memicu exit (bukan TP).
                'beakeven': 'sl_hit_at',
                # Trailing = SL yang sudah naik (profit terkunci), exit
                # tetap dipicu SL.
                'trailing': 'sl_hit_at',
            }
            col = col_map.get(outcome)
            closed_at = hit_at if outcome in ('tp3', 'sl', 'beakeven',
                                             'trailing', 'invalid',
                                             'superseded') else None

            if col:
                conn.execute(
                    f"UPDATE signals SET outcome = ?, {col} = ? "
                    f"WHERE key = ?",
                    (outcome, hit_at, key)
                )
            else:
                conn.execute(
                    "UPDATE signals SET outcome = ? WHERE key = ?",
                    (outcome, key)
                )

            if closed_at and closed_price is not None:
                conn.execute(
                    "UPDATE signals SET closed_at = ?, closed_price = ? WHERE key = ?",
                    (closed_at, closed_price, key)
                )
            return True

    def save_active_signal(self, key: str, ticker: str, asset_type: str,
                           signal_type: str, price: float, tp1: float,
                           tp2: float, tp3: float, sl: float,
                           score: float, quality: str, reason: str,
                           extra_data: Dict | None = None,
                           name: str = '',
                           outcome: str = 'open') -> bool:
        """Save or update an active signal for TP/SL tracking.

        Persists the signal to DB so it survives bot restarts.

        Tiap sinyal punya barisnya sendiri (key-nya unik per instances
        sinyal, lihat ``make_signal_key``), jadi sinyal berikutnya untuk
        aset yang sama TIDAK menghapus riwayat sinyal yang lama. Dulu
        key-nya cuma prefix+ticker+user dan ditulis dengan
        INSERT OR REPLACE - baris lama ikut hilang, lengkap dengan
        outcome, jam TP/SL, dan harga exitnya. Di DB produksi 83% baris
        history hilang karena itu.

        Kalau key-nya sudah ada (sinyal yang sama disimpan ulang),
        datanya diperbarui tapi outcome, jam TP, jam tutup, dan harga
        exit TIDAK disentuh - progres TP/SL yang sudah tercatat tidak
        boleh hilang.

        ``name`` disimpan terpisah supaya sinyal yang dipulihkan setelah
        restart masih menampilkan nama aset (mis. "Aerodrome Finance"), bukan
        cuma ticker-nya.

        ``outcome`` default 'open' = posisi yang dipantau TP/SL-nya. Nilai
        lain (mis. 'info') = sinyal hanya informasi: tetap tersimpan supaya
        cooldown & anti-duplikat tetap bekerja, tapi tidak dimuat ulang jadi
        posisi aktif (lihat ``load_active_signals``).
        """
        self.initialize()
        import json
        extra_json = json.dumps(extra_data) if extra_data else None

        with self._get_conn() as conn:
            conn.execute("""
                INSERT INTO signals
                (key, ticker, name, asset_type, signal_type, price,
                 target_price, tp1, tp2, tp3, stop_loss,
                 score, quality, reason, extra_data, outcome)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    ticker = excluded.ticker,
                    name = excluded.name,
                    asset_type = excluded.asset_type,
                    signal_type = excluded.signal_type,
                    price = excluded.price,
                    target_price = excluded.target_price,
                    tp1 = excluded.tp1,
                    tp2 = excluded.tp2,
                    tp3 = excluded.tp3,
                    stop_loss = excluded.stop_loss,
                    score = excluded.score,
                    quality = excluded.quality,
                    reason = excluded.reason,
                    extra_data = excluded.extra_data
            """, (key, ticker, name, asset_type, signal_type, price,
                  tp3, tp1, tp2, tp3, sl,
                  score, quality, reason, extra_json, outcome))
            return True

    def load_active_signals(self) -> Dict[str, Dict]:
        """Load all active (open) signals from DB.

        Returns dict matching the in-memory last_buy_signals format.
        Used on bot startup to restore signal tracking state.

        Sinyal yang sudah kena TP1/TP2 (outcome 'tp1'/'tp2') juga
        dimuat: posisinya masih hidup, jadi TP2/TP3 berikutnya masih
        harus dipantau. Kalau tidak dimuat, setiap restart = notifikasi
        TP2/TP3 untuk sinyal itu hilang permanen.
        """
        self.initialize()
        import json
        result = {}
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM signals WHERE outcome IS NULL "
                "OR outcome IN ('open', 'tp1', 'tp2')"
            ).fetchall()

        for row in rows:
            # Convert sqlite3.Row to dict (Row doesn't support .get() in all Python versions)
            row = dict(row)
            key = row['key']
            extra = {}
            if row.get('extra_data'):
                try:
                    extra = json.loads(row['extra_data'])
                except Exception:
                    pass

            result[key] = {
                'name': row.get('name') or row['ticker'],
                'entry': row.get('price') or 0,
                'tp1': row.get('tp1') or 0,
                'tp2': row.get('tp2') or 0,
                'tp3': row.get('tp3') or 0,
                'sl': row.get('stop_loss') or 0,
                'time': row.get('created_at'),
                'tp_hit': {
                    'tp1': bool(row.get('tp1_hit_at')),
                    'tp2': bool(row.get('tp2_hit_at')),
                    'tp3': bool(row.get('tp3_hit_at')),
                },
                'type': row.get('asset_type'),
                # Arah harus 'LONG'/'SHORT'. Kolom signal_type berisi
                # 'BUY'/'SELL'/'REVERSAL' - bukan arah, dan kalau dipakai
                # langsung, sinyal SHORT jadi dianggap LONG setelah
                # restart (TP/SL terbalik).
                'direction': normalize_signal_direction(
                    extra.get('direction'), row.get('signal_type')),
                'ticker_raw': row.get('ticker'),
                'buy_score': row.get('score', 0),
                'quality': row.get('quality', 'WEAK'),
                'signal_type': row.get('signal_type'),
                'is_reversal': extra.get('is_reversal', False),
                'atr': extra.get('atr') or 0,
                'user_id': extra.get('user_id'),
                'timeframe': extra.get('timeframe'),
                # SL yang sudah digeser (breakeven/trailing) harus ikut
                # dipulihkan. Kalau tidak, level trailing dihitung ulang dari
                # harga terbaru setelah restart - SL bisa turun lagi dan
                # profit yang sudah terkunci hilang.
                'sl_lock': extra.get('sl_lock'),
                # Restore tp_hit status from DB
                'tp_hit': {
                    'tp1': bool(row.get('tp1_hit_at')),
                    'tp2': bool(row.get('tp2_hit_at')),
                    'tp3': bool(row.get('tp3_hit_at')),
                },
            }

        return result

    # === NOTIFICATION MARKERS (replaces file-based markers) ===

    def check_notification_sent_today(self, marker_type: str) -> bool:
        """Check if notification was already sent today.

        Args:
            marker_type: 'morning' or 'bsjp'

        Returns:
            True if sent today, False otherwise
        """
        self.initialize()
        from datetime import datetime, timezone, timedelta
        WIB = timezone(timedelta(hours=7))
        today = datetime.now(WIB).date().isoformat()

        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT sent_date FROM notification_markers WHERE marker_type = ?",
                (marker_type,)
            ).fetchone()
            if row:
                return bool(row['sent_date'] == today)
        return False

    def mark_notification_sent_today(self, marker_type: str) -> bool:
        """Mark notification as sent today.

        Args:
            marker_type: 'morning' or 'bsjp'
        """
        self.initialize()
        from datetime import datetime, timezone, timedelta
        WIB = timezone(timedelta(hours=7))
        now = datetime.now(WIB)
        today = now.date().isoformat()

        with self._get_conn() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO notification_markers (marker_type, sent_date, updated_at)
                VALUES (?, ?, ?)
            """, (marker_type, today, now.isoformat()))
        return True

    @staticmethod
    def _closed_in_profit(row) -> bool:
        """Apakah sinyal ini benar-benar tutup di sisi profit.

        Dipakai untuk exit 'trailing': labelnya menandai exit-nya SL yang
        bergerak, tapi harga saat posisi ditutup bisa melompat ke sisi loss
        (gap). Kalau tidak dicek, win rate ikut dipangar.
        """
        import json

        entry = row['price']
        closed = row['closed_price']
        if entry is None or closed is None:
            return False
        extra = {}
        if row['extra_data']:
            try:
                extra = json.loads(row['extra_data'])
            except Exception:
                extra = {}
        direction = normalize_signal_direction(
            extra.get('direction'), row['signal_type'])
        if direction == 'SHORT':
            return bool(closed < entry)
        return bool(closed > entry)

    def get_signal_stats(self, asset_type: str | None = None) -> Dict:
        """Get aggregate win-rate stats for signals.

        Returns:
            dict with total, open, closed, tp1_count, tp2_count, tp3_count,
            sl_count, beakeven_count, trailing_count, superseded_count,
            recovered_count,
            tp_rate, sl_rate, avg_tp_hit
        """
        self.initialize()
        base = {
            'total': 0, 'open': 0, 'closed': 0,
            'tp1_count': 0, 'tp2_count': 0, 'tp3_count': 0, 'sl_count': 0,
            'beakeven_count': 0, 'trailing_count': 0, 'superseded_count': 0,
            'recovered_count': 0,
            'tp_rate': 0.0, 'sl_rate': 0.0, 'avg_tp_hit': 0.0,
        }
        with self._get_conn() as conn:
            where = f"WHERE asset_type = '{asset_type}'" if asset_type else ""
            try:
                rows = conn.execute(
                    f"SELECT outcome, price, closed_price, signal_type, "
                    f"extra_data FROM signals {where}").fetchall()
            except Exception:
                return base
            base['total'] = len(rows)
            wins = 0
            for row in rows:
                o = row['outcome']
                if not o or o == 'open':
                    base['open'] += 1
                elif o == 'tp1':
                    # Posisi masih hidup (partial profit di TP1) - bukan
                    # sinyal yang sudah tutup. Kalau dihitung sebagai
                    # closed, win rate ikut dipangar.
                    base['open'] += 1
                    base['tp1_count'] += 1
                elif o == 'tp2':
                    base['open'] += 1
                    base['tp2_count'] += 1
                elif o == 'tp3':
                    base['tp3_count'] += 1
                    wins += 1
                elif o == 'sl':
                    base['sl_count'] += 1
                elif o == 'beakeven':
                    base['beakeven_count'] += 1
                    # Trailing stop idealnya menutup di profit (SL-nya sudah
                    # naik di atas entry), tapi harga bisa melompat melewati
                    # level SL. Yang dihitung sebagai win hanya yang
                    # benar-benar tutup di sisi profit - kalau tidak, win
                    # rate-nya dipangar.
                    if self._closed_in_profit(row):
                        wins += 1
                elif o == 'trailing':
                    base['trailing_count'] += 1
                    if self._closed_in_profit(row):
                        wins += 1
                elif o == 'superseded':
                    # Posisi digantikan sinyal baru untuk aset yang sama.
                    # Bukan win dan bukan loss (ditutup karena sinyal baru,
                    # bukan karena harga), jadi tidak masuk denominator
                    # win rate - tapi tetap dihitung supaya angkanya
                    # cocok dengan total.
                    base['superseded_count'] += 1
                elif o == 'recovered':
                    # Riwayat yang dipulihkan dari snapshot harian
                    # (scripts/pulihkan_riwayat_sinyal.py). Hasil exit-nya
                    # tidak diketahui, jadi bukan win dan bukan loss.
                    base['recovered_count'] += 1
            base['closed'] = (base['tp3_count'] + base['sl_count'] +
                              base['beakeven_count'] + base['trailing_count'])
            if base['closed'] > 0:
                base['tp_rate'] = round(wins / base['closed'] * 100, 1)
                base['sl_rate'] = round(base['sl_count'] / base['closed'] * 100, 1)
                # Rata-rata level TP yang tercapai. Exit trailing dihitung
                # sebagai TP2 (TP2 sudah kena sebelum trailing aktif).
                tp_total = (base['tp1_count'] + base['tp2_count'] * 2 +
                            base['tp3_count'] * 3 + base['trailing_count'] * 2)
                tp_n = (base['tp1_count'] + base['tp2_count'] +
                        base['tp3_count'] + base['trailing_count'])
                base['avg_tp_hit'] = round(tp_total / tp_n, 2) if tp_n > 0 else 0
            return base

    def add_alert(self, user_id: int, ticker: str, target_price: float,
                  alert_type: str = 'buy') -> int:
        """Add a price alert."""
        self.initialize()
        with self._get_conn() as conn:
            cursor = conn.execute(
                """INSERT INTO price_alerts
                   (user_id, ticker, target_price, alert_type)
                   VALUES (?, ?, ?, ?)""",
                (user_id, ticker.upper(), target_price, alert_type)
            )
            return cast(int, cursor.lastrowid)

    def get_user_alerts(self, user_id: int) -> List[Dict]:
        """Get all untriggered alerts for a user."""
        self.initialize()
        with self._get_conn() as conn:
            rows = conn.execute(
                """SELECT * FROM price_alerts WHERE user_id = ?
                   AND triggered = 0 ORDER BY created_at DESC""",
                (user_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_alert(self, user_id: int, ticker: str) -> bool:
        """Delete a price alert."""
        self.initialize()
        with self._get_conn() as conn:
            cursor = conn.execute(
                """DELETE FROM price_alerts
                   WHERE user_id = ? AND ticker = ?""",
                (user_id, ticker.upper())
            )
            return cast(int, cursor.rowcount) > 0

    def get_active_alerts_for_ticker(self, ticker: str) -> List[Dict]:
        """Get all active alerts for a specific ticker."""
        self.initialize()
        with self._get_conn() as conn:
            rows = conn.execute(
                """SELECT * FROM price_alerts WHERE ticker = ?
                   AND triggered = 0""",
                (ticker.upper(),)
            ).fetchall()
            return [dict(r) for r in rows]

    def trigger_alert(self, alert_id: int) -> bool:
        """Mark an alert as triggered."""
        self.initialize()
        with self._get_conn() as conn:
            cursor = conn.execute(
                "UPDATE price_alerts SET triggered = 1 WHERE id = ?",
                (alert_id,)
            )
            return cast(int, cursor.rowcount) > 0

    # === STATISTICS ===

    def stats(self) -> Dict[str, int]:
        """Get database statistics."""
        self.initialize()
        with self._get_conn() as conn:
            stats = {}
            for table in ['users', 'favorites', 'portfolio', 'signals', 'price_alerts']:
                row = conn.execute(
                    f"SELECT COUNT(*) as cnt FROM {table}"
                ).fetchone()
                stats[table] = row['cnt']
            return stats

    def close(self):
        """Close the connection for current thread."""
        if hasattr(self._local, 'conn') and self._local.conn is not None:
            self._local.conn.close()
            self._local.conn = None


# Singleton instance
db = Database()


# === MIGRATION HELPERS ===

def migrate_from_json(user_data_file: str = 'user_data.json',
                     signals_file: str = 'last_signals.json') -> bool:
    """One-time migration from JSON files to SQLite.

    Returns True if migration was performed, False if files don't exist
    or migration already done.
    """
    if not os.path.exists(user_data_file) and not os.path.exists(signals_file):
        return False

    logger.info("Starting JSON to SQLite migration...")
    db.initialize()

    # Migrate user data
    if os.path.exists(user_data_file):
        try:
            with open(user_data_file, 'r', encoding='utf-8') as f:
                user_data = json.load(f)
            for user_id_str, user_info in user_data.items():
                try:
                    user_id = int(user_id_str)
                except (ValueError, TypeError):
                    continue

                # Create user
                db.upsert_user(
                    user_id=user_id,
                    username=user_info.get('username'),
                    first_name=user_info.get('first_name')
                )

                # Update notification settings
                notif_settings = {
                    k: user_info.get(k, DEFAULT_NOTIFICATIONS.get(k, False))
                    for k in DEFAULT_NOTIFICATIONS
                }
                # Data JSON lama masih pakai satu flag untuk crypto.
                # Sekarang notifikasi crypto dipecah per arah, jadi flag
                # lamanya dialihkan ke arah LONG (rekomendasi beli yang
                # mereka terima selama ini) dan SHORT tetap opt-in.
                if user_info.get('notif_crypto'):
                    notif_settings['notif_crypto_long'] = True
                db.update_notifications(user_id, **notif_settings)

                # Migrate favorites
                favorites = user_info.get('favorites', [])
                if isinstance(favorites, list):
                    for ticker in favorites:
                        if isinstance(ticker, str):
                            db.add_favorite(user_id, ticker)

            logger.info(f"Migrated {len(user_data)} users from JSON")
        except Exception as e:
            logger.error(f"User data migration failed: {e}")

    # Migrate signals
    if os.path.exists(signals_file):
        try:
            with open(signals_file, 'r', encoding='utf-8') as f:
                signals = json.load(f)
            for key, signal_data in signals.items():
                # Format lama pakai 'ticker', format yang sekarang pakai
                # 'ticker_raw' — terima keduanya.
                ticker = signal_data.get('ticker_raw') or signal_data.get('ticker') or 'UNKNOWN'
                signal_type = signal_data.get('signal_type', 'BUY')
                asset_type = signal_data.get('asset_type', 'stock')
                db.save_signal(
                    key=key,
                    ticker=ticker,
                    asset_type=asset_type,
                    signal_type=signal_type,
                    price=signal_data.get('price') or signal_data.get('entry'),
                    # target_price = TP3 (target akhir), konsisten dengan
                    # save_active_signal() dan save_user_data().
                    target_price=(signal_data.get('tp3')
                                  or signal_data.get('target_price')
                                  or signal_data.get('tp')),
                    stop_loss=signal_data.get('stop_loss') or signal_data.get('sl'),
                    score=signal_data.get('score'),
                    quality=signal_data.get('quality'),
                    reason=signal_data.get('reason'),
                    name=signal_data.get('name') or '',
                    extra_data={k: v for k, v in signal_data.items()
                                if k not in ['ticker', 'signal_type', 'asset_type',
                                              'price', 'target_price', 'stop_loss',
                                              'score', 'quality', 'reason',
                                              'entry', 'tp', 'sl']}
                )
            logger.info(f"Migrated {len(signals)} signals from JSON")
        except Exception as e:
            logger.error(f"Signals migration failed: {e}")

    logger.info("Migration complete!")
    return True
