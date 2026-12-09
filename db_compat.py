import os
import re
import sqlite3
import datetime
from decimal import Decimal

# Ensure PyMySQL Connection.cursor accepts cursorclass= keyword argument
try:
    import pymysql
    import pymysql.connections
    _orig_pymysql_cursor = pymysql.connections.Connection.cursor
    def _compat_pymysql_cursor(self, cursor=None, cursorclass=None, **kwargs):
        c = cursor if cursor is not None else cursorclass
        if c is not None:
            return _orig_pymysql_cursor(self, cursor=c, **kwargs)
        return _orig_pymysql_cursor(self, **kwargs)
    pymysql.connections.Connection.cursor = _compat_pymysql_cursor
except Exception:
    pass


class DictCursorMarker:
    """Marker class for DictCursor compatibility when MySQLdb is not installed."""
    pass


class SQLiteCompatCursor:
    def __init__(self, sqlite_conn, is_dict=False):
        self._conn = sqlite_conn
        self._cursor = sqlite_conn.cursor()
        self._is_dict = is_dict
        self._last_rows = []
        self._idx = 0

    def _translate_query(self, query):
        q = query
        # Translate MySQL %s placeholders to SQLite ?
        q = q.replace("%s", "?")
        # Translate DEFAULT CURRENT_TIMESTAMP / DEFAULT CURRENT_DATE with explicit Philippine Standard Time (+8 hours) in SQLite DDL
        q = re.sub(r"\bDEFAULT\s+CURRENT_TIMESTAMP\b", "DEFAULT (datetime('now', '+8 hours'))", q, flags=re.IGNORECASE)
        q = re.sub(r"\bDEFAULT\s+CURRENT_DATE\b", "DEFAULT (date('now', '+8 hours'))", q, flags=re.IGNORECASE)
        # Translate MySQL NOW() and CURDATE() to Philippine Standard Time (+8 hours)
        q = re.sub(r"\bNOW\(\)", "datetime('now', '+8 hours')", q, flags=re.IGNORECASE)
        q = re.sub(r"\bCURDATE\(\)", "date('now', '+8 hours')", q, flags=re.IGNORECASE)
        q = re.sub(r"\bCURRENT_DATE\b", "date('now', '+8 hours')", q, flags=re.IGNORECASE)
        q = re.sub(r"\bCURRENT_TIMESTAMP\b", "datetime('now', '+8 hours')", q, flags=re.IGNORECASE)
        q = re.sub(r"\bCURRENT_TIME\b", "time('now', '+8 hours')", q, flags=re.IGNORECASE)
        q = re.sub(
            r"DATEDIFF\(\s*date\('now',\s*'\+8 hours'\)\s*,\s*last_active\s*\)",
            "CAST(julianday('now', '+8 hours') - julianday(COALESCE(last_active, datetime('now', '+8 hours'))) AS INTEGER)",
            q,
            flags=re.IGNORECASE,
        )
        # Translate MySQL INT AUTO_INCREMENT PRIMARY KEY to SQLite
        q = re.sub(r"\bINT\s+AUTO_INCREMENT\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", q, flags=re.IGNORECASE)
        q = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "INTEGER PRIMARY KEY AUTOINCREMENT", q, flags=re.IGNORECASE)
        return q

    def _convert_params(self, params):
        if params is None:
            return ()
        converted = []
        for p in params:
            if isinstance(p, Decimal):
                converted.append(float(p))
            elif isinstance(p, datetime.datetime):
                converted.append(p.strftime("%Y-%m-%d %H:%M:%S"))
            elif isinstance(p, datetime.date):
                converted.append(p.strftime("%Y-%m-%d"))
            else:
                converted.append(p)
        return tuple(converted)

    def _enrich_value(self, col_name, val):
        if val is None:
            return None
        if col_name in ("date",) and isinstance(val, str):
            try:
                return datetime.datetime.strptime(val[:10], "%Y-%m-%d").date()
            except Exception:
                return val
        if col_name in ("expires_at", "created_at") and isinstance(val, str):
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    return datetime.datetime.strptime(val, fmt)
                except Exception:
                    pass
        if col_name in ("balance", "amount", "previous_balance", "new_balance") and isinstance(val, (int, float)):
            return Decimal(str(round(val, 2)))
        return val

    def execute(self, query, params=None):
        # Handle information_schema query for /db_structure
        if "information_schema.columns" in query.lower():
            self._last_rows = []
            tables = self._cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            for (tname,) in tables:
                cols = self._cursor.execute(f"PRAGMA table_info({tname})").fetchall()
                for c in cols:
                    row_dict = {
                        "TABLE_NAME": tname,
                        "COLUMN_NAME": c[1],
                        "COLUMN_TYPE": c[2],
                        "IS_NULLABLE": "NO" if c[3] else "YES",
                        "COLUMN_DEFAULT": c[4],
                        "COLUMN_KEY": "PRI" if c[5] else "",
                        "EXTRA": "auto_increment" if c[5] else "",
                    }
                    self._last_rows.append(row_dict if self._is_dict else tuple(row_dict.values()))
            self._idx = 0
            return

        sql = self._translate_query(query)
        conv_params = self._convert_params(params)
        self._cursor.execute(sql, conv_params)

        if self._cursor.description:
            col_names = [d[0] for d in self._cursor.description]
            raw_rows = self._cursor.fetchall()
            self._last_rows = []
            for r in raw_rows:
                enriched = [self._enrich_value(col_names[i], r[i]) for i in range(len(col_names))]
                if self._is_dict:
                    self._last_rows.append(dict(zip(col_names, enriched)))
                else:
                    self._last_rows.append(tuple(enriched))
        else:
            self._last_rows = []
        self._idx = 0

    def fetchone(self):
        if self._idx < len(self._last_rows):
            row = self._last_rows[self._idx]
            self._idx += 1
            return row
        return None

    def fetchall(self):
        rows = self._last_rows[self._idx :]
        self._idx = len(self._last_rows)
        return rows

    @property
    def lastrowid(self):
        return getattr(self._cursor, "lastrowid", None)

    @property
    def rowcount(self):
        return getattr(self._cursor, "rowcount", -1)

    def close(self):
        try:
            self._cursor.close()
        except Exception:
            pass


class SQLiteCompatConnection:
    def __init__(self, db_path):
        self._conn = sqlite3.connect(db_path, check_same_thread=False)

    def cursor(self, cursorclass=None, dictionary=False):
        is_dict = bool(dictionary or cursorclass is not None)
        return SQLiteCompatCursor(self._conn, is_dict=is_dict)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass


def init_sqlite_db(db_path):
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS students (
            student_id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id VARCHAR(50) UNIQUE NOT NULL,
            full_name VARCHAR(100) NOT NULL,
            email VARCHAR(120) UNIQUE NOT NULL,
            parent_email VARCHAR(120),
            contact_number VARCHAR(20),
            strand VARCHAR(50),
            guardian_name VARCHAR(100),
            grade_level VARCHAR(20),
            password VARCHAR(255) NOT NULL,
            pin VARCHAR(10) DEFAULT '1234',
            security_q1 VARCHAR(255),
            security_a1 VARCHAR(255),
            security_q2 VARCHAR(255),
            security_a2 VARCHAR(255),
            security_q3 VARCHAR(255),
            security_a3 VARCHAR(255),
            balance NUMERIC(10, 2) DEFAULT 0.00,
            qr_code VARCHAR(255),
            profile_pic VARCHAR(255),
            dynamic_qr_token VARCHAR(64) DEFAULT NULL,
            dynamic_qr_expires_at BIGINT DEFAULT NULL,
            status VARCHAR(20) DEFAULT 'active',
            last_active TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS admins (
            admin_id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name VARCHAR(100) NOT NULL,
            contact_number VARCHAR(20),
            email VARCHAR(120) UNIQUE NOT NULL,
            password VARCHAR(255) NOT NULL,
            status VARCHAR(20) DEFAULT 'approved',
            is_main_admin INTEGER DEFAULT 0,
            security_q1 VARCHAR(255),
            security_a1 VARCHAR(255),
            security_q2 VARCHAR(255),
            security_a2 VARCHAR(255),
            security_q3 VARCHAR(255),
            security_a3 VARCHAR(255),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS staff (
            staff_id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name VARCHAR(100) NOT NULL,
            contact_number VARCHAR(20),
            email VARCHAR(120) UNIQUE NOT NULL,
            password VARCHAR(255) NOT NULL,
            staff_qr VARCHAR(255),
            status VARCHAR(20) DEFAULT 'approved',
            security_q1 VARCHAR(255),
            security_a1 VARCHAR(255),
            security_q2 VARCHAR(255),
            security_a2 VARCHAR(255),
            security_q3 VARCHAR(255),
            security_a3 VARCHAR(255),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS otps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email VARCHAR(120) NOT NULL,
            otp_code VARCHAR(20) NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS topups (
            topup_id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER,
            payment_mode VARCHAR(50) DEFAULT 'gcash',
            method VARCHAR(50),
            gcash_number VARCHAR(30),
            gcash_owner VARCHAR(100),
            amount NUMERIC(10, 2) NOT NULL,
            reference_number VARCHAR(100),
            screenshot_path VARCHAR(255),
            proof_image VARCHAR(255),
            status VARCHAR(20) DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS transactions (
            transaction_id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER,
            staff_id INTEGER,
            admin_id INTEGER,
            customer_name VARCHAR(100),
            amount NUMERIC(10, 2) NOT NULL,
            previous_balance NUMERIC(10, 2),
            new_balance NUMERIC(10, 2),
            status VARCHAR(20) DEFAULT 'completed',
            remarks TEXT,
            type VARCHAR(30) DEFAULT 'purchase',
            payment_mode VARCHAR(30) DEFAULT 'cash',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS unregistered_transactions (
            transaction_id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id INTEGER,
            customer_name VARCHAR(100),
            contact_number VARCHAR(20),
            amount NUMERIC(10, 2),
            payment_mode VARCHAR(30) DEFAULT 'cash',
            qr_code VARCHAR(255),
            status VARCHAR(20) DEFAULT 'completed',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS staff_totals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id INTEGER,
            amount NUMERIC(10, 2),
            mode VARCHAR(30),
            category VARCHAR(50),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS canteen_products (
            product_id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(100) NOT NULL,
            description VARCHAR(255) DEFAULT 'Fresh canteen item',
            category VARCHAR(30) DEFAULT 'Main',
            price NUMERIC(10, 2) NOT NULL,
            image_path VARCHAR(255),
            icon VARCHAR(20) DEFAULT '🍽️',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS pending_counter_orders (
            order_id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_token VARCHAR(64) UNIQUE NOT NULL,
            staff_id INTEGER NOT NULL,
            amount NUMERIC(10, 2) NOT NULL,
            items_summary TEXT,
            cart_json TEXT,
            status VARCHAR(20) DEFAULT 'pending',
            paid_by_student_id INTEGER,
            paid_by_name VARCHAR(100),
            transaction_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            paid_at DATETIME
        );

        CREATE TABLE IF NOT EXISTS canteen_categories (
            category_id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(60) UNIQUE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    for stmt in (
        "ALTER TABLE students ADD COLUMN dynamic_qr_token VARCHAR(64) DEFAULT NULL",
        "ALTER TABLE students ADD COLUMN dynamic_qr_expires_at BIGINT DEFAULT NULL",
        "ALTER TABLE students ADD COLUMN profile_pic_data TEXT DEFAULT NULL",
        "ALTER TABLE admins ADD COLUMN status VARCHAR(20) DEFAULT 'approved'",
        "ALTER TABLE admins ADD COLUMN is_main_admin INTEGER DEFAULT 0",
        "ALTER TABLE staff ADD COLUMN status VARCHAR(20) DEFAULT 'approved'",
    ):
        try:
            conn.execute(stmt)
        except Exception:
            pass
    try:
        conn.execute("UPDATE admins SET status = 'approved' WHERE status IS NULL OR status = ''")
        conn.execute("UPDATE staff SET status = 'approved' WHERE status IS NULL OR status = ''")
        cur_check = conn.execute("SELECT COUNT(*) FROM admins WHERE is_main_admin = 1 AND status = 'approved'")
        if (cur_check.fetchone() or [0])[0] == 0:
            conn.execute("UPDATE admins SET is_main_admin = 1 WHERE status = 'approved'")
    except Exception:
        pass
    try:
        conn.execute("""
            UPDATE transactions
            SET customer_name = (SELECT full_name FROM students WHERE students.student_id = transactions.student_id)
            WHERE student_id IS NOT NULL AND (customer_name IS NULL OR customer_name = '' OR customer_name = 'Walk-in')
        """)
    except Exception:
        pass
    conn.commit()
    conn.close()


_MYSQL_SCHEMA_CHECKED = False


def ensure_mysql_schema(conn):
    """Ensure core tables exist and password columns are wide enough in MySQL."""
    global _MYSQL_SCHEMA_CHECKED
    if _MYSQL_SCHEMA_CHECKED:
        return
    _MYSQL_SCHEMA_CHECKED = True
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS admins (
                admin_id INT AUTO_INCREMENT PRIMARY KEY,
                full_name VARCHAR(100) NOT NULL,
                contact_number VARCHAR(20),
                email VARCHAR(120) UNIQUE NOT NULL,
                password VARCHAR(255) NOT NULL,
                status VARCHAR(20) DEFAULT 'approved',
                is_main_admin TINYINT(1) DEFAULT 0,
                security_q1 VARCHAR(255),
                security_a1 VARCHAR(255),
                security_q2 VARCHAR(255),
                security_a2 VARCHAR(255),
                security_q3 VARCHAR(255),
                security_a3 VARCHAR(255),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS staff (
                staff_id INT AUTO_INCREMENT PRIMARY KEY,
                full_name VARCHAR(100) NOT NULL,
                contact_number VARCHAR(20),
                email VARCHAR(120) UNIQUE NOT NULL,
                password VARCHAR(255) NOT NULL,
                staff_qr VARCHAR(255),
                status VARCHAR(20) DEFAULT 'approved',
                security_q1 VARCHAR(255),
                security_a1 VARCHAR(255),
                security_q2 VARCHAR(255),
                security_a2 VARCHAR(255),
                security_q3 VARCHAR(255),
                security_a3 VARCHAR(255),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS students (
                student_id INT AUTO_INCREMENT PRIMARY KEY,
                school_id VARCHAR(50) UNIQUE NOT NULL,
                full_name VARCHAR(100) NOT NULL,
                email VARCHAR(120) UNIQUE NOT NULL,
                parent_email VARCHAR(120),
                contact_number VARCHAR(20),
                grade_level VARCHAR(20),
                strand VARCHAR(50),
                guardian_name VARCHAR(100),
                pin VARCHAR(255) DEFAULT '1234',
                password VARCHAR(255) NOT NULL,
                security_q1 VARCHAR(255),
                security_a1 VARCHAR(255),
                security_q2 VARCHAR(255),
                security_a2 VARCHAR(255),
                security_q3 VARCHAR(255),
                security_a3 VARCHAR(255),
                balance DECIMAL(10, 2) DEFAULT 0.00,
                qr_code VARCHAR(255),
                profile_pic VARCHAR(255) DEFAULT NULL,
                dynamic_qr_token VARCHAR(64) DEFAULT NULL,
                dynamic_qr_expires_at BIGINT DEFAULT NULL,
                status VARCHAR(20) DEFAULT 'active',
                last_active TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                transaction_id INT AUTO_INCREMENT PRIMARY KEY,
                student_id INT,
                staff_id INT,
                admin_id INT,
                type ENUM('purchase', 'topup', 'refund') NOT NULL,
                amount DECIMAL(10, 2) NOT NULL,
                previous_balance DECIMAL(10, 2) DEFAULT 0.00,
                new_balance DECIMAL(10, 2) DEFAULT 0.00,
                payment_mode VARCHAR(20) DEFAULT 'wallet',
                customer_name VARCHAR(100) DEFAULT NULL,
                remarks VARCHAR(255),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (student_id) REFERENCES students(student_id) ON DELETE SET NULL,
                FOREIGN KEY (staff_id) REFERENCES staff(staff_id) ON DELETE SET NULL,
                FOREIGN KEY (admin_id) REFERENCES admins(admin_id) ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS topups (
                topup_id INT AUTO_INCREMENT PRIMARY KEY,
                student_id INT NOT NULL,
                amount DECIMAL(10, 2) NOT NULL,
                payment_mode VARCHAR(50) DEFAULT 'Cash',
                reference_number VARCHAR(100),
                status ENUM('pending', 'approved', 'rejected') DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (student_id) REFERENCES students(student_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS otps (
                id INT AUTO_INCREMENT PRIMARY KEY,
                email VARCHAR(120) NOT NULL,
                otp_code VARCHAR(20) NOT NULL,
                expires_at DATETIME NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS canteen_products (
                product_id INT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                description VARCHAR(255) DEFAULT 'Fresh canteen item',
                category VARCHAR(30) DEFAULT 'Main',
                price NUMERIC(10, 2) NOT NULL,
                image_path VARCHAR(255),
                icon VARCHAR(20) DEFAULT '🍽️',
                stock INT DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_counter_orders (
                order_id INT AUTO_INCREMENT PRIMARY KEY,
                order_token VARCHAR(64) UNIQUE NOT NULL,
                staff_id INT NOT NULL,
                amount DECIMAL(10, 2) NOT NULL,
                items_summary TEXT,
                cart_json LONGTEXT,
                status VARCHAR(20) DEFAULT 'pending',
                paid_by_student_id INT DEFAULT NULL,
                paid_by_name VARCHAR(100) DEFAULT NULL,
                transaction_id INT DEFAULT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                paid_at DATETIME DEFAULT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS canteen_categories (
                category_id INT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(60) UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
        for tbl in ("students", "admins", "staff"):
            try:
                cur.execute(f"ALTER TABLE {tbl} MODIFY COLUMN password VARCHAR(255) NOT NULL")
            except Exception:
                pass
        try:
            cur.execute("ALTER TABLE students ADD COLUMN profile_pic VARCHAR(255) DEFAULT NULL")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE students ADD COLUMN profile_pic_data MEDIUMTEXT DEFAULT NULL")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE students ADD COLUMN dynamic_qr_token VARCHAR(64) DEFAULT NULL")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE students ADD COLUMN dynamic_qr_expires_at BIGINT DEFAULT NULL")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE canteen_products ADD COLUMN stock INT DEFAULT 0")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE canteen_products MODIFY COLUMN category VARCHAR(60) DEFAULT 'Main'")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE admins ADD COLUMN status VARCHAR(20) DEFAULT 'approved'")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE admins ADD COLUMN is_main_admin TINYINT(1) DEFAULT 0")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE staff ADD COLUMN status VARCHAR(20) DEFAULT 'approved'")
        except Exception:
            pass
        try:
            cur.execute("UPDATE admins SET status = 'approved' WHERE status IS NULL OR status = ''")
            cur.execute("UPDATE staff SET status = 'approved' WHERE status IS NULL OR status = ''")
            cur.execute("SELECT COUNT(*) FROM admins WHERE is_main_admin = 1 AND status = 'approved'")
            cnt_row = cur.fetchone()
            main_cnt = (list(cnt_row.values())[0] if isinstance(cnt_row, dict) else cnt_row[0]) if cnt_row else 0
            if not main_cnt:
                cur.execute("UPDATE admins SET is_main_admin = 1 WHERE status = 'approved'")
        except Exception:
            pass
        try:
            cur.execute("""
                UPDATE transactions
                SET customer_name = (SELECT full_name FROM students WHERE students.student_id = transactions.student_id)
                WHERE student_id IS NOT NULL AND (customer_name IS NULL OR customer_name = '' OR customer_name = 'Walk-in')
            """)
        except Exception:
            pass
        conn.commit()
        cur.close()
    except Exception:
        pass
