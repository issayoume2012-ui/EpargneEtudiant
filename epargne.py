import os
import sqlite3
import base64
import mimetypes
from datetime import date, datetime, timedelta
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
import urllib.parse
import urllib.request
import urllib.error
import json
import html
import time

import pandas as pd
import streamlit as st

try:
    import openpyxl  # nécessaire pour les exports Excel
except ImportError:
    openpyxl = None

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2.pool import ThreadedConnectionPool
except ImportError:
    psycopg2 = None
    RealDictCursor = None
    ThreadedConnectionPool = None

from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage

DB_PATH = Path("epargne_etudiant.db")

ADMIN_NAME = "Abdou Latif ALD"
ADMIN_USERNAME = "iy@2012"
ADMIN_PASSWORD = "issayoume2026"

WHATSAPP = "777521969"
COUNTRY_CODE = "221"
CURRENCY = "FCFA"

# Sécurité de session : les identifiants existants ne sont pas modifiés.
SESSION_TIMEOUT_SECONDS = 45 * 60
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCK_SECONDS = 60

def secret_or_env(name, default=""):
    """Lit d'abord Streamlit Secrets, puis les variables d'environnement."""
    try:
        value = st.secrets.get(name, "")
    except Exception:
        value = ""
    return value or os.getenv(name, default)


# ============================================================
# NOTIFICATIONS WHATSAPP ADMINISTRATEUR
# ============================================================
# Le numéro WHATSAPP ci-dessus reste la destination administrative.
# Pour un envoi réellement automatique, renseignez dans Streamlit Secrets
# ou les variables d'environnement :
#   WHATSAPP_API_TOKEN
#   WHATSAPP_PHONE_NUMBER_ID
#   WHATSAPP_GRAPH_VERSION (facultatif, défaut v23.0)
# L'application continue de fonctionner sans ces secrets : dans ce cas,
# elle génère simplement un lien WhatsApp de secours.
WHATSAPP_API_TOKEN = secret_or_env("WHATSAPP_API_TOKEN", "")
WHATSAPP_PHONE_NUMBER_ID = secret_or_env("WHATSAPP_PHONE_NUMBER_ID", "")
WHATSAPP_GRAPH_VERSION = secret_or_env("WHATSAPP_GRAPH_VERSION", "v23.0")


def whatsapp_admin_notification(title, message):
    """Envoie une notification automatique au WhatsApp de l'administration.

    - Si Meta WhatsApp Cloud API est configurée : envoi serveur-à-serveur.
    - Sinon : retour d'un lien wa.me de secours, sans bloquer l'opération métier.
    - Une erreur WhatsApp ne fait jamais échouer l'enregistrement en base.
    """
    text = f"🔔 {title}\n\n{message}".strip()
    admin_phone = normalize_phone(WHATSAPP)

    if not WHATSAPP_API_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        return {
            "sent": False,
            "mode": "link",
            "url": whatsapp_link(admin_phone, text),
            "error": "WHATSAPP_API_TOKEN / WHATSAPP_PHONE_NUMBER_ID non configurés.",
        }

    endpoint = (
        f"https://graph.facebook.com/{WHATSAPP_GRAPH_VERSION}/"
        f"{WHATSAPP_PHONE_NUMBER_ID}/messages"
    )
    payload = {
        "messaging_product": "whatsapp",
        "to": admin_phone,
        "type": "text",
        "text": {"preview_url": False, "body": text[:4096]},
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {WHATSAPP_API_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read().decode("utf-8", errors="replace")
        return {"sent": True, "mode": "cloud_api", "response": body}
    except urllib.error.HTTPError as exc:
        try:
            details = exc.read().decode("utf-8", errors="replace")
        except Exception:
            details = str(exc)
        return {
            "sent": False,
            "mode": "cloud_api",
            "url": whatsapp_link(admin_phone, text),
            "error": f"WhatsApp API HTTP {exc.code}: {details[:1000]}",
        }
    except Exception as exc:
        return {
            "sent": False,
            "mode": "cloud_api",
            "url": whatsapp_link(admin_phone, text),
            "error": str(exc)[:1000],
        }


def notify_admin_whatsapp(title, message):
    """Journalise discrètement une tentative de notification sans casser l'application."""
    try:
        result = whatsapp_admin_notification(title, message)
        status = "envoyée" if result.get("sent") else "non envoyée / lien de secours disponible"
        audit_log(
            "Notification WhatsApp administrateur",
            "whatsapp_notification",
            None,
            f"{title}: {status}; mode={result.get('mode', 'inconnu')}",
        )
        return result
    except Exception as exc:
        # L'alerte WhatsApp ne doit jamais empêcher l'enregistrement métier.
        return {"sent": False, "mode": "error", "error": str(exc)[:1000]}


# Configuration Supabase / PostgreSQL.
# On lit d'abord .streamlit/secrets.toml, puis les variables d'environnement.
# Supabase/PostgreSQL : accepte les deux formats de secrets :
#   [postgres] host/port/database/user/password/sslmode
# ou des clés plates SUPABASE_DB_* / SUPABASE_* .
def postgres_secret(name, default=""):
    try:
        section = st.secrets.get("postgres", {})
        if hasattr(section, "get"):
            value = section.get(name, "")
            if value not in (None, ""):
                return value
    except Exception:
        pass
    return secret_or_env(name, default)

SUPABASE_DB_URL = secret_or_env("SUPABASE_DB_URL", "")
SUPABASE_HOST = postgres_secret("host", "") or secret_or_env("SUPABASE_HOST", "")
SUPABASE_PORT = str(postgres_secret("port", "5432") or "5432")
SUPABASE_DATABASE = postgres_secret("database", "postgres") or secret_or_env("SUPABASE_DATABASE", "postgres")
SUPABASE_USER = postgres_secret("user", "") or secret_or_env("SUPABASE_USER", "")
SUPABASE_PASSWORD = postgres_secret("password", "") or secret_or_env("SUPABASE_PASSWORD", "")
SUPABASE_SSLMODE = postgres_secret("sslmode", "require") or "require"
SUPABASE_CONNECT_TIMEOUT = int(postgres_secret("connect_timeout", "10") or 10)

# Visuel de marque fourni pour l'application et les bulletins PDF.
ASSET_IMAGE = Path(__file__).with_name("peo.png")

BRAND_NAVY = "#122A55"
BRAND_BLUE = "#A9D4F5"
BRAND_PINK = "#F5A7B8"
BRAND_GREEN = "#1F7A6E"
BRAND_RED = "#A64B4B"
BRAND_CREAM = "#FBF8F2"
BRAND_GOLD = "#D89A2B"

st.set_page_config(
    page_title="Épargne Étudiant",
    page_icon="💰",
    layout="wide",
    initial_sidebar_state="collapsed",
    menu_items={"Get help": None, "Report a bug": None, "About": None},
)

# Réduit la barre d'outils Streamlit lorsque cette option est disponible.
try:
    st.set_option("client.toolbarMode", "minimal")
except Exception:
    pass


# ============================================================
# IDENTITÉ VISUELLE
# ============================================================

def inject_brand_css():
    st.markdown(
        f"""
        <style>
        :root {{
            --brand-navy: {BRAND_NAVY};
            --brand-blue: {BRAND_BLUE};
            --brand-pink: {BRAND_PINK};
            --brand-green: {BRAND_GREEN};
            --brand-red: {BRAND_RED};
            --brand-cream: {BRAND_CREAM};
            --brand-gold: {BRAND_GOLD};
        }}

        .stApp {{
            background:
                radial-gradient(circle at 95% 0%, rgba(169,212,245,.22), transparent 28%),
                linear-gradient(180deg, #ffffff 0%, {BRAND_CREAM} 100%);
        }}

        [data-testid="stHeader"] {{
            background: rgba(255,255,255,.82);
        }}

        /* Verrouillage visuel de l'interface Streamlit : aucun menu, outil,
           bouton de partage/déploiement ou élément décoratif Streamlit visible. */
        [data-testid="stHeader"],
        [data-testid="stToolbar"],
        [data-testid="stDecoration"],
        [data-testid="stStatusWidget"],
        [data-testid="stAppDeployButton"],
        [data-testid="stDeployButton"],
        [data-testid="stMainMenu"],
        #MainMenu,
        footer,
        button[kind="headerNoPadding"] {{
            display: none !important;
            visibility: hidden !important;
            height: 0 !important;
            min-height: 0 !important;
            max-height: 0 !important;
            overflow: hidden !important;
            pointer-events: none !important;
        }}

        /* Les éléments Streamlit masqués ne doivent pas conserver d'espace
           cliquable, notamment sur les petits écrans. */
        [data-testid="stAppViewContainer"] {{
            padding-top: 0 !important;
        }}
        [data-testid="stHeader"] * {{
            display: none !important;
        }}

        /* Masque également les anciens sélecteurs utilisés par certaines
           versions de Streamlit. */
        button[title="Deploy"],
        button[aria-label="Deploy"],
        [aria-label="Main menu"],
        [aria-label="Share"] {{
            display: none !important;
            visibility: hidden !important;
            pointer-events: none !important;
        }}

        [data-testid="stSidebar"] {{
            background: linear-gradient(180deg, {BRAND_NAVY} 0%, #1D3B68 62%, #274C79 100%);
        }}

        [data-testid="stSidebar"] * {{
            color: white !important;
        }}

        [data-testid="stSidebar"] .stButton > button {{
            border: 1px solid rgba(255,255,255,.22);
            background: rgba(255,255,255,.08);
            color: white !important;
        }}

        .brand-hero {{
            border-radius: 24px;
            padding: 28px 30px;
            margin: 4px 0 22px 0;
            background: linear-gradient(135deg, rgba(255,255,255,.97), rgba(238,247,253,.96));
            border: 1px solid rgba(18,42,85,.10);
            box-shadow: 0 14px 36px rgba(18,42,85,.09);
        }}

        .brand-kicker {{
            color: {BRAND_GREEN};
            font-weight: 800;
            letter-spacing: .08em;
            text-transform: uppercase;
            font-size: .82rem;
            margin-bottom: 6px;
        }}

        .brand-title {{
            color: {BRAND_NAVY};
            font-size: clamp(2rem, 4vw, 3.2rem);
            line-height: 1.02;
            font-weight: 900;
            margin: 0;
        }}

        .brand-subtitle {{
            color: #40536C;
            font-size: 1.08rem;
            line-height: 1.5;
            margin-top: 12px;
            margin-bottom: 0;
        }}

        /* Cadre unique pour toutes les photos : même hauteur, même ratio, même alignement. */
        .brand-photo-wrap {{
            width: 100%;
            aspect-ratio: 16 / 9;
            border-radius: 22px;
            overflow: hidden;
            background: linear-gradient(135deg, #eaf5fc, #fff5f7);
            border: 1px solid rgba(18,42,85,.10);
            box-shadow: 0 12px 28px rgba(18,42,85,.12);
        }}

        .brand-photo-wrap img {{
            width: 100%;
            height: 100%;
            display: block;
            object-fit: cover;
            object-position: center center;
        }}

        .photo-card {{
            width: 100%;
            aspect-ratio: 16 / 9;
            border-radius: 22px;
            overflow: hidden;
            background: linear-gradient(135deg, #eaf5fc, #fff5f7);
            box-shadow: 0 14px 32px rgba(18,42,85,.14);
            border: 1px solid rgba(18,42,85,.10);
        }}

        .photo-card img {{
            width: 100%;
            height: 100%;
            object-fit: cover;
            object-position: center;
            display: block;
        }}

        .section-title {{
            color: {BRAND_NAVY};
            font-weight: 850;
            font-size: 1.35rem;
            margin: 8px 0 12px 0;
        }}

        .metric-card {{
            background: rgba(255,255,255,.94);
            border: 1px solid rgba(18,42,85,.09);
            border-radius: 20px;
            padding: 18px 20px;
            min-height: 108px;
            box-shadow: 0 8px 24px rgba(18,42,85,.07);
        }}

        .metric-label {{
            color: #607089;
            font-size: .88rem;
            font-weight: 700;
        }}

        .metric-value {{
            color: {BRAND_NAVY};
            font-size: 1.65rem;
            font-weight: 900;
            margin-top: 5px;
        }}

        .info-card {{
            background: linear-gradient(135deg, rgba(169,212,245,.24), rgba(245,167,184,.18));
            border: 1px solid rgba(18,42,85,.08);
            border-radius: 18px;
            padding: 16px 18px;
            margin: 8px 0 18px 0;
        }}

        div[data-testid="stMetric"] {{
            background: rgba(255,255,255,.92);
            border: 1px solid rgba(18,42,85,.08);
            border-radius: 18px;
            padding: 12px 16px;
            box-shadow: 0 7px 22px rgba(18,42,85,.06);
        }}

        .stButton > button, .stDownloadButton > button {{
            border-radius: 12px;
            font-weight: 750;
            border: 1px solid rgba(18,42,85,.14);
        }}

        .stButton > button[kind="primary"] {{
            background: {BRAND_NAVY};
        }}

        .stDataFrame {{
            border-radius: 14px;
            overflow: hidden;
        }}

        div[data-testid="stExpander"] {{
            border-radius: 16px;
            border: 1px solid rgba(18,42,85,.10);
            background: rgba(255,255,255,.75);
        }}

        /* ---------- Écran de connexion ---------- */
        .login-shell {{
            max-width: 1160px;
            margin: 4vh auto 0 auto;
        }}

        .login-card {{
            background: rgba(255,255,255,.97);
            border: 1px solid rgba(18,42,85,.10);
            border-radius: 28px;
            padding: 28px;
            box-shadow: 0 22px 60px rgba(18,42,85,.12);
            height: 100%;
        }}

        .login-photo {{
            width: 100%;
            aspect-ratio: 4 / 3;
            border-radius: 22px;
            overflow: hidden;
            background: linear-gradient(135deg, #eaf5fc, #fff5f7);
            border: 1px solid rgba(18,42,85,.10);
        }}

        .login-photo img {{
            width: 100%;
            height: 100%;
            object-fit: cover;
            object-position: center;
            display: block;
        }}

        .login-badge {{
            display:inline-block;
            padding:7px 12px;
            border-radius:999px;
            background:rgba(31,122,110,.10);
            color:#1F7A6E;
            font-weight:800;
            font-size:.78rem;
            letter-spacing:.05em;
            text-transform:uppercase;
            margin-bottom:12px;
        }}

        .login-title {{
            color:#122A55;
            font-size:clamp(2.1rem,4vw,3.4rem);
            line-height:1.02;
            font-weight:950;
            margin-bottom:10px;
        }}

        .login-subtitle {{
            color:#53657d;
            font-size:1.05rem;
            line-height:1.55;
            margin-bottom:25px;
        }}

        .login-panel {{
            padding: 30px;
        }}

        .login-panel .stButton > button {{
            min-height:48px;
            border-radius:14px;
            font-size:1rem;
        }}

        .global-report-card {{
            border-radius: 22px;
            padding: 22px;
            background: linear-gradient(135deg, rgba(18,42,85,.97), rgba(39,76,121,.94));
            color: white;
            box-shadow: 0 16px 36px rgba(18,42,85,.15);
            margin: 8px 0 20px 0;
        }}

        @media (max-width: 800px) {{
            .login-shell {{ margin-top: 2vh; }}
            .login-card {{ padding:18px; border-radius:22px; }}
            .login-panel {{ padding:20px; }}
            .login-photo {{ aspect-ratio: 16 / 10; }}
            .brand-hero {{ padding:22px; }}
        }}
        </style>
        """,
        unsafe_allow_html=True,
    )


def asset_image_html(css_class="brand-photo-wrap", alt="Épargne Étudiant"):
    """Retourne l'image de marque en HTML pour conserver exactement le même cadrage partout."""
    if not ASSET_IMAGE.exists():
        return ""
    try:
        mime = mimetypes.guess_type(str(ASSET_IMAGE))[0] or "image/jpeg"
        data = base64.b64encode(ASSET_IMAGE.read_bytes()).decode("ascii")
        return f'<div class="{css_class}"><img src="data:{mime};base64,{data}" alt="{alt}"></div>'
    except Exception:
        return ""


def brand_hero(title="Épargne Étudiant", subtitle="Petits efforts, grands projets !", compact=False):
    if ASSET_IMAGE.exists():
        left, right = st.columns([1.15, 0.85] if not compact else [1.5, 0.5])
        with left:
            st.markdown(
                f"""
                <div class="brand-hero">
                    <div class="brand-kicker">Épargne Étudiant</div>
                    <div class="brand-title">{title}</div>
                    <p class="brand-subtitle">{subtitle}</p>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with right:
            st.image(str(ASSET_IMAGE), use_container_width=True)
    else:
        st.markdown(
            f"""
            <div class="brand-hero">
                <div class="brand-kicker">Épargne Étudiant</div>
                <div class="brand-title">{title}</div>
                <p class="brand-subtitle">{subtitle}</p>
            </div>
            """,
            unsafe_allow_html=True,
        )


inject_brand_css()


# ============================================================
# BASE DE DONNÉES
# ============================================================


class PostgresCursorAdapter:
    """Adaptateur compatible avec sqlite3 tout en utilisant psycopg2."""

    def __init__(self, cursor):
        self.cursor = cursor

    def execute(self, query, params=None):
        self.cursor.execute(query.replace("?", "%s"), params)
        return self

    def executemany(self, query, params=None):
        self.cursor.executemany(query.replace("?", "%s"), params)
        return self

    def fetchone(self):
        return self.cursor.fetchone()

    def fetchmany(self, size=None):
        return self.cursor.fetchmany() if size is None else self.cursor.fetchmany(size)

    def fetchall(self):
        return self.cursor.fetchall()

    def close(self):
        return self.cursor.close()

    @property
    def description(self):
        return self.cursor.description

    @property
    def rowcount(self):
        return self.cursor.rowcount

    def __iter__(self):
        return iter(self.cursor)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def __getattr__(self, name):
        return getattr(self.cursor, name)


class PostgresConnectionAdapter:
    """Connexion PostgreSQL avec une API proche de sqlite3."""

    def __init__(self, con):
        self._con = con

    def cursor(self, *args, **kwargs):
        return PostgresCursorAdapter(self._con.cursor(*args, **kwargs))

    def execute(self, query, params=None):
        cur = self.cursor()
        cur.execute(query, params)
        return cur

    def executemany(self, query, params=None):
        cur = self.cursor()
        cur.executemany(query, params)
        return cur

    def commit(self):
        return self._con.commit()

    def rollback(self):
        return self._con.rollback()

    def close(self):
        return self._con.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def __getattr__(self, name):
        return getattr(self._con, name)


def postgres_dsn():
    """Construit la connexion Supabase/PostgreSQL."""
    if SUPABASE_DB_URL:
        return SUPABASE_DB_URL
    return (
        f"host={SUPABASE_HOST} "
        f"port={SUPABASE_PORT} "
        f"dbname={SUPABASE_DATABASE} "
        f"user={SUPABASE_USER} "
        f"password={SUPABASE_PASSWORD} "
        f"sslmode={SUPABASE_SSLMODE} "
        f"connect_timeout={SUPABASE_CONNECT_TIMEOUT}"
    )


def use_supabase():
    """Retourne True uniquement si PostgreSQL Supabase est réellement configuré."""
    configured = bool(
        SUPABASE_DB_URL
        or (SUPABASE_HOST and SUPABASE_USER and SUPABASE_PASSWORD)
    )
    return configured and psycopg2 is not None


def require_supabase():
    """Empêche silencieusement l'application de basculer vers SQLite."""
    if not use_supabase():
        missing = []
        if not SUPABASE_HOST: missing.append("host")
        if not SUPABASE_USER: missing.append("user")
        if not SUPABASE_PASSWORD: missing.append("password")
        if psycopg2 is None: missing.append("psycopg2-binary")
        details = ", ".join(missing) if missing else "configuration PostgreSQL"
        raise RuntimeError(
            "Supabase PostgreSQL n'est pas disponible. Vérifiez les secrets [postgres] "
            f"et requirements.txt ({details})."
        )


def supabase_health_check():
    """Teste réellement la connexion et la présence du schéma Supabase."""
    require_supabase()
    with db() as con:
        row = con.execute(
            "SELECT current_database() AS db, current_schema() AS schema, NOW() AS server_time"
        ).fetchone()
        tables = {}
        for table in (
            "members", "contributions", "loans", "loan_installments",
            "loan_votes", "member_messages", "member_reminders",
        ):
            found = con.execute(
                "SELECT to_regclass(?) AS name", (f"public.{table}",)
            ).fetchone()
            tables[table] = bool(found and found.get("name"))
        return row, tables


@st.cache_resource(show_spinner=False)
def get_pg_pool(dsn=None):
    """
    Pool PostgreSQL partagé par l'application.
    Évite d'ouvrir une nouvelle connexion Supabase à chaque requête.
    """
    if not use_supabase() or ThreadedConnectionPool is None:
        return None

    dsn = dsn or postgres_dsn()
    return ThreadedConnectionPool(
        minconn=1,
        maxconn=5,
        dsn=dsn,
        cursor_factory=RealDictCursor,
        connect_timeout=8,
        application_name="epargne-etudiant",
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
    )


@contextmanager
def db():
    """
    Connexion PostgreSQL Supabase réutilisée via un pool.
    SQLite reste disponible uniquement comme secours local.
    """
    if use_supabase():
        pool = get_pg_pool(postgres_dsn())
        if pool is None:
            raise RuntimeError("Le pool PostgreSQL n'est pas disponible.")

        raw_con = pool.getconn()
        con = PostgresConnectionAdapter(raw_con)
        try:
            raw_cur = raw_con.cursor()
            raw_cur.execute("SET search_path TO public")
            raw_cur.close()
            yield con
            raw_con.commit()
        except Exception:
            raw_con.rollback()
            raise
        finally:
            # Nettoyage de la transaction avant de remettre la connexion
            # dans le pool. On ne ferme surtout pas la connexion ici.
            try:
                raw_con.rollback()
            except Exception:
                pass
            pool.putconn(raw_con)
    else:
        con = sqlite3.connect(DB_PATH)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

def sql(query):
    """Adapte les placeholders SQLite (?) vers PostgreSQL (%s)."""
    if use_supabase():
        return query.replace("?", "%s")
    return query


def read_sql(query, params=None):
    """Lecture SQL robuste sans passer par pandas.read_sql_query."""
    with db() as con:
        cur = con.cursor()
        cur.execute(sql(query), params or [])
        rows = cur.fetchall()
        description = cur.description or []
        columns = [d[0] for d in description]
        cur.close()
    if not rows:
        return pd.DataFrame(columns=columns)
    if isinstance(rows[0], dict):
        return pd.DataFrame(rows, columns=columns)
    return pd.DataFrame([tuple(r) for r in rows], columns=columns)


def migrate_database(con):
    """Migration de l'ancien schéma SQLite."""
    if use_supabase():
        return

    def columns(table):
        return {row["name"] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}

    specs = {
        "members": {
            "phone": "TEXT",
            "monthly_target": "REAL DEFAULT 0",
            "notes": "TEXT",
            "active": "INTEGER DEFAULT 1",
            "member_username": "TEXT",
            "member_password": "TEXT",
            "member_login_active": "INTEGER DEFAULT 0",
            "created_at": "TEXT",
        },
        "contributions": {
            "payment_date": "TEXT",
            "month_label": "TEXT",
            "note": "TEXT",
            "created_at": "TEXT",
        },
        "loans": {
            "loan_date": "TEXT",
            "interest_rate": "REAL DEFAULT 0",
            "total_due": "REAL DEFAULT 0",
            "duration_months": "INTEGER DEFAULT 1",
            "first_due_date": "TEXT",
            "status": "TEXT DEFAULT 'Actif'",
            "note": "TEXT",
            "created_at": "TEXT",
            "total_interest_rate": "REAL DEFAULT 0",
            "installments_count": "INTEGER DEFAULT 1",
            "admin_approved": "INTEGER DEFAULT 0",
            "admin_approval_reason": "TEXT",
            "admin_approved_at": "TEXT",
            "admin_approval_mode": "TEXT",
        },
        "loan_installments": {
            "installment_number": "INTEGER DEFAULT 1",
            "due_date": "TEXT",
            "amount_due": "REAL DEFAULT 0",
            "amount_paid": "REAL DEFAULT 0",
            "payment_date": "TEXT",
            "note": "TEXT",
            "created_at": "TEXT",
            "expected_amount": "REAL DEFAULT 0",
            "paid_date": "TEXT",
            "paid_amount": "REAL DEFAULT 0",
        },
        "loan_votes": {
            "loan_id": "INTEGER",
            "voter_member_id": "INTEGER",
            "decision": "TEXT DEFAULT 'En attente'",
            "comment": "TEXT",
            "created_at": "TEXT",
        },
        "member_messages": {
            "member_id": "INTEGER",
            "sender_role": "TEXT DEFAULT 'member'",
            "sender_member_id": "INTEGER",
            "subject": "TEXT",
            "message": "TEXT",
            "message_type": "TEXT DEFAULT 'message'",
            "is_read": "INTEGER DEFAULT 0",
            "attachment_name": "TEXT",
            "attachment_mime": "TEXT",
            "attachment_data": "BLOB",
            "created_at": "TEXT",
        },
        "member_reminders": {
            "member_id": "INTEGER",
            "reminder_type": "TEXT",
            "title": "TEXT",
            "message": "TEXT",
            "due_date": "TEXT",
            "whatsapp_sent": "INTEGER DEFAULT 0",
            "created_at": "TEXT",
        },
        "member_access_requests": {
            "member_id": "INTEGER",
            "submitted_name": "TEXT",
            "submitted_phone": "TEXT",
            "submitted_username": "TEXT",
            "reason": "TEXT",
            "status": "TEXT DEFAULT 'En attente'",
            "admin_note": "TEXT",
            "created_at": "TEXT",
            "resolved_at": "TEXT",
        },
    }

    for table, fields in specs.items():
        existing = columns(table)
        for field, definition in fields.items():
            if field not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {field} {definition}")

    contribution_cols = columns("contributions")
    if "payment_date" in contribution_cols:
        if "date" in contribution_cols:
            con.execute(
                "UPDATE contributions SET payment_date = date "
                "WHERE payment_date IS NULL OR payment_date = ''"
            )
        elif "contribution_date" in contribution_cols:
            con.execute(
                "UPDATE contributions SET payment_date = contribution_date "
                "WHERE payment_date IS NULL OR payment_date = ''"
            )
        con.execute(
            "UPDATE contributions SET payment_date = date('now') "
            "WHERE payment_date IS NULL OR payment_date = ''"
        )
        con.execute(
            "UPDATE contributions SET month_label = "
            "strftime('%m/%Y', payment_date) "
            "WHERE month_label IS NULL OR month_label = ''"
        )


@st.cache_resource(show_spinner=False)
def create_supabase_schema():
    """
    Prépare le schéma Supabase une seule fois par processus Streamlit.

    Compatibilité avec le changement Supabase Data API annoncé pour le
    30 octobre 2026 : cette application utilise une connexion PostgreSQL
    directe via psycopg2 / ThreadedConnectionPool (voir db()), et non
    supabase-js, PostgREST ou l'API Data pour ses opérations métier.
    Les GRANT de l'API Data ne sont donc pas nécessaires au fonctionnement
    de cette application. Les tables contiennent des données financières
    et personnelles ; on n'accorde pas ici des droits API généraux à anon
    ou authenticated. Si un accès API est ajouté ultérieurement, ses GRANT
    devront être définis explicitement, au moindre privilège, avec les
    politiques RLS appropriées, dans la migration qui crée chaque table.

    Correction importante :
    l'ancienne version créait l'index member_username AVANT d'ajouter
    member_username aux anciennes tables members. Si la table members
    existait déjà sans cette colonne, PostgreSQL arrêtait toute l'initialisation.
    """
    if not use_supabase():
        return

    with db() as con:
        cur = con.cursor()

        # ------------------------------------------------------------
        # 1. Création des tables si elles n'existent pas.
        # ------------------------------------------------------------
        table_statements = [
            """
            CREATE TABLE IF NOT EXISTS public.admins (
                id BIGSERIAL PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                full_name TEXT NOT NULL,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.members (
                id BIGSERIAL PRIMARY KEY,
                full_name TEXT NOT NULL,
                phone TEXT,
                monthly_target NUMERIC(14,2) NOT NULL DEFAULT 0,
                notes TEXT,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                member_username TEXT UNIQUE,
                member_password TEXT,
                member_login_active BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.contributions (
                id BIGSERIAL PRIMARY KEY,
                member_id BIGINT NOT NULL REFERENCES public.members(id) ON DELETE CASCADE,
                payment_date DATE NOT NULL,
                month_label TEXT,
                amount NUMERIC(14,2) NOT NULL,
                note TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.loans (
                id BIGSERIAL PRIMARY KEY,
                member_id BIGINT NOT NULL REFERENCES public.members(id) ON DELETE CASCADE,
                loan_date DATE NOT NULL,
                principal NUMERIC(14,2) NOT NULL,
                interest_rate NUMERIC(8,4) NOT NULL DEFAULT 0,
                total_due NUMERIC(14,2) NOT NULL DEFAULT 0,
                duration_months INTEGER NOT NULL DEFAULT 1,
                first_due_date DATE NOT NULL,
                status TEXT NOT NULL DEFAULT 'Actif',
                note TEXT,
                admin_approved BOOLEAN NOT NULL DEFAULT FALSE,
                admin_approval_reason TEXT,
                admin_approved_at TIMESTAMPTZ,
                admin_approval_mode TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.loan_installments (
                id BIGSERIAL PRIMARY KEY,
                loan_id BIGINT NOT NULL REFERENCES public.loans(id) ON DELETE CASCADE,
                installment_number INTEGER NOT NULL DEFAULT 1,
                due_date DATE NOT NULL,
                amount_due NUMERIC(14,2) NOT NULL DEFAULT 0,
                amount_paid NUMERIC(14,2) NOT NULL DEFAULT 0,
                payment_date DATE,
                note TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.loan_votes (
                id BIGSERIAL PRIMARY KEY,
                loan_id BIGINT NOT NULL REFERENCES public.loans(id) ON DELETE CASCADE,
                voter_member_id BIGINT NOT NULL REFERENCES public.members(id) ON DELETE CASCADE,
                decision TEXT NOT NULL DEFAULT 'En attente',
                comment TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE(loan_id, voter_member_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.member_messages (
                id BIGSERIAL PRIMARY KEY,
                member_id BIGINT NOT NULL REFERENCES public.members(id) ON DELETE CASCADE,
                sender_role TEXT NOT NULL DEFAULT 'member',
                sender_member_id BIGINT REFERENCES public.members(id) ON DELETE SET NULL,
                subject TEXT,
                message TEXT NOT NULL,
                message_type TEXT NOT NULL DEFAULT 'message',
                is_read BOOLEAN NOT NULL DEFAULT FALSE,
                attachment_name TEXT,
                attachment_mime TEXT,
                attachment_data BYTEA,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.member_reminders (
                id BIGSERIAL PRIMARY KEY,
                member_id BIGINT NOT NULL REFERENCES public.members(id) ON DELETE CASCADE,
                reminder_type TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                due_date DATE,
                whatsapp_sent BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS public.member_access_requests (
                id BIGSERIAL PRIMARY KEY,
                member_id BIGINT REFERENCES public.members(id) ON DELETE SET NULL,
                submitted_name TEXT NOT NULL,
                submitted_phone TEXT,
                submitted_username TEXT,
                reason TEXT,
                status TEXT NOT NULL DEFAULT 'En attente',
                admin_note TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                resolved_at TIMESTAMPTZ
            )
            """,
        ]

        for statement in table_statements:
            cur.execute(statement)

        # ------------------------------------------------------------
        # 2. Migration douce des anciennes tables.
        # IMPORTANT : les colonnes sont ajoutées AVANT les index.
        # ------------------------------------------------------------
        alter_statements = [
            # members
            "ALTER TABLE public.members ADD COLUMN IF NOT EXISTS full_name TEXT",
            "ALTER TABLE public.members ADD COLUMN IF NOT EXISTS phone TEXT",
            "ALTER TABLE public.members ADD COLUMN IF NOT EXISTS monthly_target NUMERIC(14,2) DEFAULT 0",
            "ALTER TABLE public.members ADD COLUMN IF NOT EXISTS notes TEXT",
            "ALTER TABLE public.members ADD COLUMN IF NOT EXISTS active BOOLEAN DEFAULT TRUE",
            "ALTER TABLE public.members ADD COLUMN IF NOT EXISTS member_username TEXT",
            "ALTER TABLE public.members ADD COLUMN IF NOT EXISTS member_password TEXT",
            "ALTER TABLE public.members ADD COLUMN IF NOT EXISTS member_login_active BOOLEAN DEFAULT FALSE",
            "ALTER TABLE public.members ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()",

            # member_messages
            "ALTER TABLE public.member_messages ADD COLUMN IF NOT EXISTS attachment_name TEXT",
            "ALTER TABLE public.member_messages ADD COLUMN IF NOT EXISTS attachment_mime TEXT",
            "ALTER TABLE public.member_messages ADD COLUMN IF NOT EXISTS attachment_data BYTEA",

            # contributions
            "ALTER TABLE public.contributions ADD COLUMN IF NOT EXISTS member_id BIGINT",
            "ALTER TABLE public.contributions ADD COLUMN IF NOT EXISTS payment_date DATE",
            "ALTER TABLE public.contributions ADD COLUMN IF NOT EXISTS month_label TEXT",
            "ALTER TABLE public.contributions ADD COLUMN IF NOT EXISTS amount NUMERIC(14,2) DEFAULT 0",
            "ALTER TABLE public.contributions ADD COLUMN IF NOT EXISTS note TEXT",
            "ALTER TABLE public.contributions ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()",

            # loans
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS member_id BIGINT",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS loan_date DATE",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS principal NUMERIC(14,2) DEFAULT 0",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS interest_rate NUMERIC(8,4) DEFAULT 0",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS total_due NUMERIC(14,2) DEFAULT 0",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS duration_months INTEGER DEFAULT 1",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS first_due_date DATE",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'Actif'",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS note TEXT",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS total_interest_rate NUMERIC(8,4) DEFAULT 0",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS installments_count INTEGER DEFAULT 1",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS admin_approved BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS admin_approval_reason TEXT",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS admin_approved_at TIMESTAMPTZ",
            "ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS admin_approval_mode TEXT",

            # loan_installments
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS loan_id BIGINT",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS installment_number INTEGER DEFAULT 1",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS due_date DATE",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS amount_due NUMERIC(14,2) DEFAULT 0",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS amount_paid NUMERIC(14,2) DEFAULT 0",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS payment_date DATE",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS note TEXT",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS expected_amount NUMERIC(14,2) DEFAULT 0",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS paid_date DATE",
            "ALTER TABLE public.loan_installments ADD COLUMN IF NOT EXISTS paid_amount NUMERIC(14,2) DEFAULT 0",
        ]

        for statement in alter_statements:
            cur.execute(statement)

        # Valeurs par défaut pour les anciennes lignes.
        cur.execute("""
            UPDATE public.members
            SET active = COALESCE(active, TRUE),
                monthly_target = COALESCE(monthly_target, 0),
                member_login_active = COALESCE(member_login_active, FALSE)
            WHERE active IS NULL
               OR monthly_target IS NULL
               OR member_login_active IS NULL
        """)

        # Nettoyage des anciennes lignes d'en-tête importées par erreur
        # (ex. full_name / phone / monthly_target / notes). Elles ne sont
        # pas de vrais membres et provoquent des sélections impossibles.
        cur.execute("""
            DELETE FROM public.members
            WHERE lower(trim(COALESCE(full_name, ''))) IN ('full_name', 'nom complet', 'nom_complet')
              AND lower(trim(COALESCE(phone, ''))) IN ('phone', 'telephone', 'téléphone')
              AND lower(trim(COALESCE(notes, ''))) IN ('notes', 'note')
        """)

        # ------------------------------------------------------------
        # 3. Index APRES création/migration des colonnes.
        # ------------------------------------------------------------
        index_statements = [
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_members_member_username_unique
            ON public.members(member_username)
            WHERE member_username IS NOT NULL
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_members_active_name
            ON public.members(active, full_name)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_contributions_member_date
            ON public.contributions(member_id, payment_date DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_loans_member_date
            ON public.loans(member_id, loan_date DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_installments_loan_due
            ON public.loan_installments(loan_id, due_date)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_loan_votes_unique
            ON public.loan_votes(loan_id, voter_member_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_member_messages_member_created
            ON public.member_messages(member_id, created_at DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_member_reminders_member_created
            ON public.member_reminders(member_id, created_at DESC)
            """,
        ]

        for statement in index_statements:
            cur.execute(statement)

        # ------------------------------------------------------------
        # 4. Administrateur initial.
        # ------------------------------------------------------------
        cur.execute(
            """
            INSERT INTO public.admins (username, password, full_name)
            VALUES (?, ?, ?)
            ON CONFLICT (username) DO NOTHING
            """,
            (ADMIN_USERNAME, ADMIN_PASSWORD, ADMIN_NAME),
        )

        # ------------------------------------------------------------
        # 5. Reprise des anciennes colonnes de prêts.
        # Une seule exécution au démarrage grâce au cache resource.
        # ------------------------------------------------------------
        try:
            # SAVEPOINT : une éventuelle erreur de compatibilité legacy
            # ne doit pas annuler les CREATE TABLE / ALTER TABLE / INDEX.
            cur.execute("SAVEPOINT legacy_upgrade")
            cur.execute("""
                UPDATE public.loans
                SET interest_rate = CASE
                        WHEN COALESCE(interest_rate, 0) = 0
                        THEN COALESCE(total_interest_rate, 0)
                        ELSE interest_rate
                    END,
                    duration_months = CASE
                        WHEN COALESCE(duration_months, 0) <= 0
                        THEN COALESCE(installments_count, 1)
                        ELSE duration_months
                    END,
                    total_due = CASE
                        WHEN COALESCE(total_due, 0) = 0
                        THEN principal * (1 + COALESCE(total_interest_rate, 0) / 100.0)
                        ELSE total_due
                    END,
                    status = COALESCE(NULLIF(status, ''), 'Actif')
            """)

            cur.execute("""
                UPDATE public.loan_installments
                SET amount_due = CASE
                        WHEN COALESCE(amount_due, 0) = 0
                        THEN COALESCE(expected_amount, 0)
                        ELSE amount_due
                    END,
                    amount_paid = CASE
                        WHEN COALESCE(amount_paid, 0) = 0
                        THEN COALESCE(paid_amount, 0)
                        ELSE amount_paid
                    END,
                    payment_date = COALESCE(payment_date, paid_date)
            """)
            cur.execute("RELEASE SAVEPOINT legacy_upgrade")
        except Exception:
            # Une ancienne structure peut ne pas posséder ces colonnes.
            cur.execute("ROLLBACK TO SAVEPOINT legacy_upgrade")
            cur.execute("RELEASE SAVEPOINT legacy_upgrade")

        cur.close()


def database_status():
    if use_supabase():
        return "Supabase PostgreSQL"
    return "SQLite local (secours)"



def sqlite_table_exists(con, table_name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone() is not None


def ensure_member_access_requests_table():
    """Garantit immédiatement l'existence de la table de récupération des accès.

    Cette migration est volontairement NON mise en cache : elle protège aussi
    les anciennes sessions Streamlit dont le cache de schéma a été créé avant
    l'ajout de cette fonctionnalité. L'opération est idempotente et très légère.
    """
    if not use_supabase():
        return
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS public.member_access_requests (
                id BIGSERIAL PRIMARY KEY,
                member_id BIGINT REFERENCES public.members(id) ON DELETE SET NULL,
                submitted_name TEXT NOT NULL,
                submitted_phone TEXT,
                submitted_username TEXT,
                reason TEXT,
                status TEXT NOT NULL DEFAULT 'En attente',
                admin_note TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                resolved_at TIMESTAMPTZ
            )
        """)
        con.commit()


@st.cache_resource(show_spinner=False)
def ensure_communication_schema():
    """Crée de façon idempotente les tables des nouvelles fonctionnalités."""
    if not use_supabase():
        return
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS public.loan_votes (
            id BIGSERIAL PRIMARY KEY, loan_id BIGINT NOT NULL REFERENCES public.loans(id) ON DELETE CASCADE,
            voter_member_id BIGINT NOT NULL REFERENCES public.members(id) ON DELETE CASCADE,
            decision TEXT NOT NULL DEFAULT 'En attente', comment TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE (loan_id, voter_member_id)
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS public.member_messages (
            id BIGSERIAL PRIMARY KEY, member_id BIGINT NOT NULL REFERENCES public.members(id) ON DELETE CASCADE,
            sender_role TEXT NOT NULL DEFAULT 'member', sender_member_id BIGINT REFERENCES public.members(id) ON DELETE SET NULL,
            subject TEXT, message TEXT NOT NULL, message_type TEXT NOT NULL DEFAULT 'message',
            is_read BOOLEAN NOT NULL DEFAULT FALSE, attachment_name TEXT, attachment_mime TEXT,
            attachment_data BYTEA, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS public.member_reminders (
            id BIGSERIAL PRIMARY KEY, member_id BIGINT NOT NULL REFERENCES public.members(id) ON DELETE CASCADE,
            reminder_type TEXT NOT NULL, title TEXT NOT NULL, message TEXT NOT NULL, due_date DATE,
            whatsapp_sent BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS public.member_access_requests (
            id BIGSERIAL PRIMARY KEY, member_id BIGINT REFERENCES public.members(id) ON DELETE SET NULL,
            submitted_name TEXT NOT NULL, submitted_phone TEXT, submitted_username TEXT, reason TEXT,
            status TEXT NOT NULL DEFAULT 'En attente', admin_note TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), resolved_at TIMESTAMPTZ
        )""")
        con.commit()


def auto_migrate_sqlite_to_supabase():
    """Importe automatiquement l'ancienne SQLite vers Supabase une seule fois."""
    if not use_supabase() or not DB_PATH.exists():
        return

    with db() as con:
        cur=con.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS public.app_migrations (
                key TEXT PRIMARY KEY,
                completed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("SELECT 1 FROM public.app_migrations WHERE key=?",
                    ("sqlite_to_supabase_v1",))
        if cur.fetchone():
            cur.close()
            return

    s=sqlite3.connect(DB_PATH)
    s.row_factory=sqlite3.Row
    try:
        with db() as pg:
            cur=pg.cursor()
            member_map={}
            if sqlite_table_exists(s,"members"):
                for m in s.execute("SELECT * FROM members ORDER BY id").fetchall():
                    legacy_name = str(m["full_name"] or "").strip().lower()
                    legacy_phone = str(m["phone"] or "").strip().lower() if "phone" in m.keys() else ""
                    legacy_notes = str(m["notes"] or "").strip().lower() if "notes" in m.keys() else ""
                    if legacy_name in {"", "full_name", "nom complet", "nom_complet"}:
                        continue
                    if legacy_name == "id" or (legacy_phone in {"phone", "telephone", "téléphone"} and legacy_notes in {"notes", "note"}):
                        continue
                    cur.execute("""
                        SELECT id FROM public.members
                        WHERE lower(trim(full_name))=lower(trim(?)) AND COALESCE(phone,'')=COALESCE(?,'')
                        LIMIT 1
                    """,(m["full_name"],m["phone"] if "phone" in m.keys() else None))
                    found=cur.fetchone()
                    if found:
                        member_map[m["id"]]=found["id"]
                    else:
                        cur.execute("""
                            INSERT INTO public.members
                            (full_name,phone,monthly_target,notes,active)
                            VALUES (?,?,?,?,?) RETURNING id
                        """,(
                            m["full_name"],
                            m["phone"] if "phone" in m.keys() else None,
                            m["monthly_target"] if "monthly_target" in m.keys() else 0,
                            m["notes"] if "notes" in m.keys() else None,
                            bool(m["active"]) if "active" in m.keys() else True,
                        ))
                        member_map[m["id"]]=cur.fetchone()["id"]

            if sqlite_table_exists(s,"contributions"):
                for c in s.execute("SELECT * FROM contributions ORDER BY id").fetchall():
                    mid=member_map.get(c["member_id"])
                    if not mid: continue
                    cur.execute("""
                        SELECT 1 FROM public.contributions
                        WHERE member_id=? AND payment_date=? AND amount=?
                        LIMIT 1
                    """,(mid,c["payment_date"],c["amount"]))
                    if not cur.fetchone():
                        cur.execute("""
                            INSERT INTO public.contributions
                            (member_id,payment_date,month_label,amount,note)
                            VALUES (?,?,?,?,?)
                        """,(
                            mid,c["payment_date"],c["month_label"],c["amount"],
                            c["note"] if "note" in c.keys() else None,
                        ))

            loan_map={}
            if sqlite_table_exists(s,"loans"):
                for l in s.execute("SELECT * FROM loans ORDER BY id").fetchall():
                    mid=member_map.get(l["member_id"])
                    if not mid: continue
                    cur.execute("""
                        SELECT id FROM public.loans
                        WHERE member_id=? AND loan_date=? AND principal=?
                        LIMIT 1
                    """,(mid,l["loan_date"],l["principal"]))
                    found=cur.fetchone()
                    if found:
                        loan_map[l["id"]]=found["id"]
                    else:
                        rate = float(l["total_interest_rate"] or 0) if "total_interest_rate" in l.keys() else 0
                        duration = int(l["installments_count"] or 1) if "installments_count" in l.keys() else 1
                        principal = float(l["principal"] or 0)
                        total_due = principal * (1 + rate / 100.0)
                        cur.execute("""
                            INSERT INTO public.loans
                            (member_id,loan_date,principal,interest_rate,total_due,
                             duration_months,first_due_date,status,note,total_interest_rate,installments_count)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id
                        """,(
                            mid,l["loan_date"],principal,rate,total_due,
                            duration,l["first_due_date"],"Actif",
                            l["note"] if "note" in l.keys() else None,
                            rate,duration,
                        ))
                        loan_map[l["id"]]=cur.fetchone()["id"]

            if sqlite_table_exists(s,"loan_installments"):
                for i in s.execute("SELECT * FROM loan_installments ORDER BY id").fetchall():
                    lid=loan_map.get(i["loan_id"])
                    if not lid: continue
                    cur.execute("""
                        SELECT 1 FROM public.loan_installments
                        WHERE loan_id=? AND installment_number=? LIMIT 1
                    """,(lid,i["installment_number"]))
                    if not cur.fetchone():
                        cur.execute("""
                            INSERT INTO public.loan_installments
                            (loan_id,installment_number,due_date,amount_due,
                             amount_paid,payment_date,note,expected_amount,paid_date,paid_amount)
                            VALUES (?,?,?,?,?,?,?,?,?,?)
                        """,(
                            lid,i["installment_number"],i["due_date"],
                            i["expected_amount"],i["paid_amount"],i["paid_date"],
                            i["note"] if "note" in i.keys() else None,
                            i["expected_amount"],i["paid_date"],i["paid_amount"],
                        ))

            cur.execute("""
                INSERT INTO public.app_migrations(key)
                VALUES (?)
                ON CONFLICT(key) DO NOTHING
            """,("sqlite_to_supabase_v1",))
            cur.close()
    finally:
        s.close()


def ensure_loan_admin_columns():
    """Garantit que les colonnes d'approbation administrative existent."""
    if use_supabase():
        with db() as con:
            con.execute("ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS admin_approved BOOLEAN NOT NULL DEFAULT FALSE")
            con.execute("ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS admin_approval_reason TEXT")
            con.execute("ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS admin_approved_at TIMESTAMPTZ")
            con.execute("ALTER TABLE public.loans ADD COLUMN IF NOT EXISTS admin_approval_mode TEXT")
            con.execute("UPDATE public.loans SET admin_approved=FALSE WHERE admin_approved IS NULL")
            con.commit()
    else:
        with db() as con:
            existing = {row["name"] for row in con.execute("PRAGMA table_info(loans)").fetchall()}
            if "admin_approved" not in existing:
                con.execute("ALTER TABLE loans ADD COLUMN admin_approved INTEGER DEFAULT 0")
            if "admin_approval_reason" not in existing:
                con.execute("ALTER TABLE loans ADD COLUMN admin_approval_reason TEXT")
            if "admin_approved_at" not in existing:
                con.execute("ALTER TABLE loans ADD COLUMN admin_approved_at TEXT")
            if "admin_approval_mode" not in existing:
                con.execute("ALTER TABLE loans ADD COLUMN admin_approval_mode TEXT")
            con.execute("UPDATE loans SET admin_approved=0 WHERE admin_approved IS NULL")
            con.commit()


def ensure_audit_schema():
    """Crée le journal d'audit de l'application de façon idempotente."""
    try:
        if use_supabase():
            with db() as con:
                con.execute("""
                    CREATE TABLE IF NOT EXISTS public.audit_logs (
                        id BIGSERIAL PRIMARY KEY,
                        actor_id BIGINT,
                        actor_name TEXT,
                        actor_role TEXT,
                        action TEXT NOT NULL,
                        entity_type TEXT,
                        entity_id TEXT,
                        details TEXT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                con.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON public.audit_logs(created_at DESC)")
                con.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_actor ON public.audit_logs(actor_id, actor_role)")
                con.commit()
        else:
            with db() as con:
                con.execute("""
                    CREATE TABLE IF NOT EXISTS audit_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        actor_id INTEGER,
                        actor_name TEXT,
                        actor_role TEXT,
                        action TEXT NOT NULL,
                        entity_type TEXT,
                        entity_id TEXT,
                        details TEXT,
                        created_at TEXT NOT NULL DEFAULT (datetime('now'))
                    )
                """)
                con.commit()
    except Exception:
        # Le journal ne doit jamais rendre l'application inutilisable.
        pass


def audit_log(action, entity_type="", entity_id=None, details="", actor=None):
    """Enregistre une action sans jamais enregistrer de mot de passe ou secret."""
    try:
        actor = actor or st.session_state.get("user") or {}
        actor_id = safe_int_id(actor.get("id")) if isinstance(actor, dict) else None
        actor_name = str(actor.get("full_name") or actor.get("username") or "Système") if isinstance(actor, dict) else "Système"
        actor_role = str(actor.get("role") or "system") if isinstance(actor, dict) else "system"
        table = "public.audit_logs" if use_supabase() else "audit_logs"
        clean_details = str(details or "").strip()
        if len(clean_details) > 4000:
            clean_details = clean_details[:4000] + "…"
        with db() as con:
            con.execute(
                f"INSERT INTO {table} (actor_id,actor_name,actor_role,action,entity_type,entity_id,details) VALUES (?,?,?,?,?,?,?)",
                (actor_id, actor_name, actor_role, str(action or "Action"), str(entity_type or ""),
                 None if entity_id is None else str(entity_id), clean_details or None),
            )
            con.commit()
    except Exception:
        pass


def get_audit_logs(limit=500, search_text=""):
    table = "public.audit_logs" if use_supabase() else "audit_logs"
    limit = max(1, min(int(limit or 500), 5000))
    query = f"""SELECT id,created_at,actor_name,actor_role,action,entity_type,entity_id,details
                FROM {table}"""
    params = []
    if str(search_text or "").strip():
        op = "ILIKE" if use_supabase() else "LIKE"
        query += f" WHERE actor_name {op} ? OR action {op} ? OR entity_type {op} ? OR details {op} ?"
        q = f"%{str(search_text).strip()}%"
        params = [q, q, q, q]
    query += f" ORDER BY created_at DESC, id DESC LIMIT {limit}"
    return read_sql(query, params)


def audit_admin_action_page():
    brand_hero("Audits", "Journal chronologique des actions effectuées dans l'application.", compact=True)
    st.info("Le journal enregistre les opérations importantes : connexions, créations, modifications, suppressions, décisions administratives, votes, messages, rappels et changements d'accès. Les mots de passe et secrets ne sont jamais enregistrés.")
    a1, a2, a3 = st.columns([2, 1, 1])
    with a1:
        audit_search = st.text_input("🔎 Rechercher dans les audits", placeholder="Nom, action, opération, membre…", key="audit_search")
    with a2:
        audit_limit = st.selectbox("Nombre de lignes", [100, 250, 500, 1000, 2500], index=2, key="audit_limit")
    with a3:
        if st.button("🔄 Actualiser les audits", use_container_width=True, key="audit_refresh"):
            st.rerun()
    adf = get_audit_logs(audit_limit, audit_search)
    if adf.empty:
        st.info("Aucune action enregistrée pour ces critères.")
    else:
        display = adf.rename(columns={
            "id":"ID", "created_at":"Date / heure", "actor_name":"Utilisateur",
            "actor_role":"Rôle", "action":"Action", "entity_type":"Objet",
            "entity_id":"ID objet", "details":"Détails"
        })
        st.dataframe(display, use_container_width=True, hide_index=True)
        st.download_button(
            "📥 Télécharger les audits en CSV",
            data=display.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"audits_epargne_{date.today().isoformat()}.csv",
            mime="text/csv",
            use_container_width=True,
        )


@st.cache_resource(show_spinner=False)
def init_db(config_fingerprint=None):
    """Initialise exclusivement Supabase PostgreSQL."""
    require_supabase()
    create_supabase_schema()
    ensure_loan_admin_columns()
    ensure_member_access_requests_table()
    ensure_communication_schema()
    ensure_audit_schema()
    # La migration SQLite historique est désactivée par défaut : elle peut
    # ralentir inutilement chaque nouveau déploiement. Elle reste disponible
    # si l'administrateur définit explicitement MIGRATE_SQLITE_TO_SUPABASE=1.
    migrate_flag = str(secret_or_env("MIGRATE_SQLITE_TO_SUPABASE", "0")).strip().lower()
    if migrate_flag in {"1", "true", "yes", "oui"}:
        auto_migrate_sqlite_to_supabase()
    return

def safe_int_id(value):
    """Convertit un identifiant PostgreSQL/Pandas en entier sans faire planter l'application.

    Certaines lignes peuvent arriver sous forme de None, NaN, pd.NA ou texte
    après une lecture PostgreSQL/Pandas. Dans ce cas, on retourne None et la
    ligne concernée peut être ignorée dans les listes de sélection.
    """
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass
    try:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return None
        number = float(value)
        if not number.is_integer():
            return None
        return int(number)
    except (TypeError, ValueError, OverflowError):
        return None


def money(value):
    try:
        value = float(value or 0)
    except Exception:
        value = 0

    return f"{value:,.0f}".replace(",", " ") + f" {CURRENCY}"


def normalize_phone(phone):
    digits = "".join(
        ch for ch in str(phone or "")
        if ch.isdigit()
    )

    if digits.startswith("00"):
        digits = digits[2:]

    if len(digits) == 9:
        digits = COUNTRY_CODE + digits

    elif digits.startswith("0") and len(digits) == 10:
        digits = COUNTRY_CODE + digits[1:]

    return digits


def month_label(d):
    names = [
        "Janvier",
        "Février",
        "Mars",
        "Avril",
        "Mai",
        "Juin",
        "Juillet",
        "Août",
        "Septembre",
        "Octobre",
        "Novembre",
        "Décembre",
    ]

    return f"{names[d.month - 1]} {d.year}"


def add_months(d, months):
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, 28)

    return date(year, month, day)


# ============================================================
# SÉCURITÉ DE SESSION
# ============================================================

def clear_auth_session():
    """Ferme proprement la session sans modifier les identifiants en base."""
    for key in (
        "user",
        "auth_last_activity",
        "auth_login_attempts",
        "auth_lock_until",
    ):
        st.session_state.pop(key, None)


def mark_authenticated(user):
    """Enregistre uniquement l'état de session après une authentification réussie."""
    st.session_state.user = user
    st.session_state.auth_last_activity = time.time()
    st.session_state.auth_login_attempts = 0
    st.session_state.auth_lock_until = 0.0


def login_is_locked():
    lock_until = float(st.session_state.get("auth_lock_until", 0.0) or 0.0)
    if time.time() < lock_until:
        remaining = max(1, int(lock_until - time.time()))
        return True, remaining
    return False, 0


def register_failed_login():
    attempts = int(st.session_state.get("auth_login_attempts", 0) or 0) + 1
    st.session_state.auth_login_attempts = attempts
    if attempts >= MAX_LOGIN_ATTEMPTS:
        st.session_state.auth_lock_until = time.time() + LOGIN_LOCK_SECONDS
        st.session_state.auth_login_attempts = 0


def enforce_session_security():
    """Déconnecte automatiquement une session inactive depuis trop longtemps."""
    user = st.session_state.get("user")
    if not user:
        return

    now = time.time()
    last_activity = float(st.session_state.get("auth_last_activity", now) or now)
    if now - last_activity > SESSION_TIMEOUT_SECONDS:
        clear_auth_session()
        st.session_state.auth_timeout_message = True
        st.rerun()

    # L'activité est rafraîchie à chaque interaction/rechargement Streamlit.
    st.session_state.auth_last_activity = now


def safe_display_text(value):
    """Évite qu'un texte utilisateur injecté dans du HTML ne devienne du HTML actif."""
    return html.escape(str(value or ""), quote=True)


# ============================================================
# AUTHENTIFICATION
# ============================================================

def authenticate(username, password):

    with db() as con:

        row = con.execute(
            """
            SELECT id, username, full_name
            FROM admins
            WHERE username=?
              AND password=?
              AND active=TRUE
            """,
            (
                username.strip(),
                password,
            )
        ).fetchone()

    return dict(row) if row else None


# Authentification d'un membre : le compte est strictement lié à un seul membre.
def authenticate_member(username, password):
    with db() as con:
        row = con.execute(
            """
            SELECT id, full_name, member_username
            FROM members
            WHERE member_username=?
              AND member_password=?
              AND member_login_active=TRUE
              AND active=TRUE
            LIMIT 1
            """,
            (username.strip(), password),
        ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["role"] = "member"
    result["member_id"] = result["id"]
    return result


def set_member_login(member_id, username, password, active=True):
    username = username.strip()
    password = password.strip()
    if not username or not password:
        raise ValueError("Le nom d'utilisateur et le mot de passe du membre sont obligatoires.")
    with db() as con:
        # Empêche qu'un même identifiant soit attribué à deux membres.
        row = con.execute(
            "SELECT id FROM members WHERE member_username=? AND id<>? LIMIT 1",
            (username, member_id),
        ).fetchone()
        if row:
            raise ValueError("Cet identifiant est déjà utilisé par un autre membre.")
        con.execute(
            """
            UPDATE members
            SET member_username=?, member_password=?, member_login_active=?
            WHERE id=?
            """,
            (username, password, bool(active), member_id),
        )
        con.commit()
    audit_log("Création / mise à jour du compte membre", "member", member_id, f"Identifiant membre mis à jour; actif={bool(active)}")


def change_member_credentials(member_id, current_password, new_username, new_password):
    """Permet à un membre déjà authentifié de changer lui-même son accès."""
    member_id = safe_int_id(member_id)
    current_password = str(current_password or "")
    new_username = str(new_username or "").strip()
    new_password = str(new_password or "").strip()
    if member_id is None:
        raise ValueError("Compte membre invalide.")
    if not current_password:
        raise ValueError("Saisissez votre mot de passe actuel pour confirmer votre identité.")
    if not new_username or not new_password:
        raise ValueError("Le nouvel identifiant et le nouveau mot de passe sont obligatoires.")
    if len(new_password) < 4:
        raise ValueError("Le nouveau mot de passe doit contenir au moins 4 caractères.")

    with db() as con:
        current = con.execute(
            "SELECT id, member_username, member_password FROM members WHERE id=? AND active=TRUE LIMIT 1",
            (member_id,),
        ).fetchone()
        if not current:
            raise ValueError("Compte membre introuvable ou désactivé.")
        if str(current["member_password"] or "") != current_password:
            raise ValueError("Le mot de passe actuel est incorrect.")
        other = con.execute(
            "SELECT id FROM members WHERE lower(member_username)=lower(?) AND id<>? LIMIT 1",
            (new_username, member_id),
        ).fetchone()
        if other:
            raise ValueError("Cet identifiant est déjà utilisé par un autre membre.")
        con.execute(
            """UPDATE members
               SET member_username=?, member_password=?, member_login_active=TRUE
               WHERE id=?""",
            (new_username, new_password, member_id),
        )
        con.commit()
    audit_log("Modification des identifiants membre", "member", member_id, "Identifiants modifiés par le membre")
    try:
        member_account_data_cached.clear()
    except Exception:
        pass


def create_member_access_request(submitted_name, submitted_phone="", submitted_username="", reason=""):
    """Enregistre une demande de récupération d'accès sans révéler le mot de passe."""
    name = str(submitted_name or "").strip()
    phone = str(submitted_phone or "").strip()
    username = str(submitted_username or "").strip()
    reason = str(reason or "").strip()
    if not name:
        raise ValueError("Votre nom complet est obligatoire pour la demande.")
    # Sécurité supplémentaire pour les anciennes sessions/cache Streamlit :
    # la table est garantie juste avant l'INSERT.
    ensure_member_access_requests_table()
    table = _table("member_access_requests")
    mt = _table("members")
    with db() as con:
        member = None
        if username:
            member = con.execute(
                f"SELECT id FROM {mt} WHERE lower(member_username)=lower(?) AND active=TRUE LIMIT 1",
                (username,),
            ).fetchone()
        if member is None and phone:
            matches = con.execute(
                f"SELECT id FROM {mt} WHERE phone=? AND active=TRUE",
                (phone,),
            ).fetchall()
            if len(matches) == 1:
                member = matches[0]
        if member is None:
            matches = con.execute(
                f"SELECT id FROM {mt} WHERE lower(trim(full_name))=lower(trim(?)) AND active=TRUE",
                (name,),
            ).fetchall()
            if len(matches) == 1:
                member = matches[0]
        # Si plusieurs personnes correspondent au nom/téléphone, on ne
        # rattache pas automatiquement la demande : l'administrateur
        # devra identifier le bon membre avant de réinitialiser l'accès.
        member_id = safe_int_id(member["id"]) if member else None
        con.execute(
            f"""INSERT INTO {table}
                (member_id, submitted_name, submitted_phone, submitted_username, reason, status)
                VALUES (?, ?, ?, ?, ?, 'En attente')""",
            (member_id, name, phone or None, username or None, reason or None),
        )
        con.commit()
    audit_log("Demande de récupération d'accès", "member_access_request", member_id, f"Demande soumise pour {name}")
    notify_admin_whatsapp(
        "Nouvelle demande d'accès",
        f"Membre : {name}\nTéléphone : {phone or 'non renseigné'}\nIdentifiant : {username or 'non renseigné'}\nMotif : {reason or 'non renseigné'}\n\nConnectez-vous à l'application pour traiter la demande.",
    )


def get_member_access_requests(pending_only=False):
    table = _table("member_access_requests")
    mt = _table("members")
    query = f"""
        SELECT ar.id, ar.member_id, COALESCE(m.full_name, ar.submitted_name) AS member_name,
               m.phone AS registered_phone, ar.submitted_name, ar.submitted_phone,
               ar.submitted_username, ar.reason, ar.status, ar.admin_note,
               ar.created_at, ar.resolved_at
        FROM {table} ar
        LEFT JOIN {mt} m ON m.id=ar.member_id
    """
    if pending_only:
        query += " WHERE ar.status='En attente'"
    query += " ORDER BY ar.created_at DESC, ar.id DESC"
    return read_sql(query)


def resolve_member_access_request(request_id, member_id, new_username, new_password, admin_note=""):
    """L'administrateur définit de nouveaux identifiants et clôture la demande."""
    request_id = safe_int_id(request_id)
    member_id = safe_int_id(member_id)
    new_username = str(new_username or "").strip()
    new_password = str(new_password or "").strip()
    admin_note = str(admin_note or "").strip()
    if request_id is None or member_id is None:
        raise ValueError("Demande ou membre invalide.")
    if not new_username or not new_password:
        raise ValueError("Le nouvel identifiant et le nouveau mot de passe sont obligatoires.")
    if len(new_password) < 4:
        raise ValueError("Le nouveau mot de passe doit contenir au moins 4 caractères.")
    with db() as con:
        other = con.execute(
            "SELECT id FROM members WHERE lower(member_username)=lower(?) AND id<>? LIMIT 1",
            (new_username, member_id),
        ).fetchone()
        if other:
            raise ValueError("Cet identifiant est déjà utilisé par un autre membre.")
        con.execute(
            """UPDATE members
               SET member_username=?, member_password=?, member_login_active=TRUE
               WHERE id=?""",
            (new_username, new_password, member_id),
        )
        con.execute(
            """UPDATE member_access_requests
               SET status='Résolue', admin_note=?, resolved_at=CURRENT_TIMESTAMP, member_id=?
               WHERE id=?""",
            (admin_note or None, member_id, request_id),
        )
        con.commit()
    audit_log("Réinitialisation d'accès membre", "member_access_request", request_id, f"Accès réinitialisé pour le membre {member_id}")
    try:
        member_account_data_cached.clear()
    except Exception:
        pass


def get_member_login_status():
    return read_sql(
        """
        SELECT id, full_name, phone, member_username, member_login_active
        FROM members
        ORDER BY full_name
        """
    )


@st.cache_data(ttl=5, show_spinner=False)
def member_account_data_cached(member_id):
    member_id = int(member_id)
    mt = 'public.members' if use_supabase() else 'members'
    ct = 'public.contributions' if use_supabase() else 'contributions'
    lt = 'public.loans' if use_supabase() else 'loans'
    it = 'public.loan_installments' if use_supabase() else 'loan_installments'

    member_df = read_sql(f"SELECT id, full_name, phone, monthly_target, notes, active, member_username, member_login_active, created_at FROM {mt} WHERE id=? LIMIT 1", [member_id])
    cdf = read_sql(f"SELECT c.id, c.member_id, m.full_name, c.payment_date, c.month_label, c.amount, c.note FROM {ct} c LEFT JOIN {mt} m ON m.id=c.member_id WHERE c.member_id=? ORDER BY c.payment_date DESC, c.id DESC", [member_id])
    ldf = read_sql(f"SELECT l.id, l.member_id, m.full_name, l.loan_date, l.principal, l.interest_rate, l.total_due, l.duration_months, l.first_due_date, l.status, l.note, l.admin_approval_reason, l.admin_approved, l.admin_approved_at FROM {lt} l LEFT JOIN {mt} m ON m.id=l.member_id WHERE l.member_id=? AND l.status IN ('Confirmé','Actif','Remboursé') ORDER BY l.loan_date DESC, l.id DESC", [member_id])
    idf = read_sql(f"SELECT i.id, i.loan_id, i.installment_number, i.due_date, i.amount_due, i.amount_paid, i.payment_date, i.note FROM {it} i JOIN {lt} l ON l.id=i.loan_id WHERE l.member_id=? AND l.status IN ('Confirmé','Actif','Remboursé') ORDER BY i.due_date, i.id", [member_id])
    rdf = read_sql(f"SELECT l.id, l.member_id, m.full_name, l.loan_date, l.principal, l.interest_rate, l.total_due, l.duration_months, l.first_due_date, l.status, l.note, l.admin_approval_reason, l.admin_approved_at FROM {lt} l LEFT JOIN {mt} m ON m.id=l.member_id WHERE l.member_id=? AND l.status IN ('Demande membre','Refusé','En attente de validation','Bloqué par un veto') ORDER BY l.loan_date DESC, l.id DESC", [member_id])

    cdf = _clean_contributions_df(cdf)
    for col in ('amount_due','amount_paid'):
        if col in idf.columns:
            idf[col] = pd.to_numeric(idf[col], errors='coerce').fillna(0)
    if not idf.empty:
        idf['reste'] = (idf['amount_due'] - idf['amount_paid']).clip(lower=0)

    total_contributed = float(pd.to_numeric(cdf.get('amount', pd.Series(dtype=float)), errors='coerce').fillna(0).sum())
    total_borrowed = float(pd.to_numeric(ldf.get('principal', pd.Series(dtype=float)), errors='coerce').fillna(0).sum())
    total_received = float(pd.to_numeric(idf.get('amount_paid', pd.Series(dtype=float)), errors='coerce').fillna(0).sum())
    total_due = float(pd.to_numeric(idf.get('amount_due', pd.Series(dtype=float)), errors='coerce').fillna(0).sum())

    return {'member': member_df, 'contributions': cdf, 'loans': ldf, 'installments': idf, 'requests': rdf,
            'total_contributed': total_contributed, 'total_borrowed': total_borrowed,
            'total_received': total_received, 'outstanding': max(total_due-total_received,0)}

def member_account_data(member_id):
    """Retourne uniquement les données du membre authentifié."""
    return member_account_data_cached(int(member_id))

def monthly_contribution_status(member_id):
    """Retourne l'état de la cotisation mensuelle du membre pour le mois courant."""
    member_id = safe_int_id(member_id)
    if member_id is None:
        return {"status": "Inconnu", "target": 0.0, "paid": 0.0, "month": month_label(date.today())}
    mt, ct = _table("members"), _table("contributions")
    with db() as con:
        row = con.execute(
            f"SELECT monthly_target FROM {mt} WHERE id=? LIMIT 1", (member_id,)
        ).fetchone()
        target = float(row["monthly_target"] or 0) if row else 0.0
        paid_row = con.execute(
            f"""SELECT COALESCE(SUM(amount),0) AS paid
                FROM {ct}
                WHERE member_id=?
                  AND payment_date >= ?
                  AND payment_date < ?""",
            (member_id, date.today().replace(day=1).isoformat(),
             add_months(date.today().replace(day=1), 1).isoformat()),
        ).fetchone()
        paid = float(paid_row["paid"] or 0) if paid_row else 0.0
    if target <= 0:
        status = "Objectif non défini"
    elif paid + 0.01 >= target:
        status = "À jour"
    else:
        status = "Non à jour"
    return {"status": status, "target": target, "paid": paid, "month": month_label(date.today())}


def submit_member_loan_request(member_id, loan_date, principal, installments, note=""):
    """Crée une demande d'emprunt proposée par le membre avec son échéancier."""
    member_id = safe_int_id(member_id)
    principal = float(principal)
    if member_id is None:
        raise ValueError("Membre invalide.")
    if principal <= 0:
        raise ValueError("Le montant demandé doit être supérieur à 0.")
    if not installments or len(installments) > 60:
        raise ValueError("La demande doit comporter entre 1 et 60 échéances.")

    normalized = []
    total = 0.0
    for idx, item in enumerate(installments, start=1):
        due_date = item.get("due_date")
        amount = float(item.get("amount", 0) or 0)
        if not due_date or amount <= 0:
            raise ValueError(f"L'échéance #{idx} est invalide.")
        normalized.append((idx, due_date, amount))
        total += amount
    if abs(total - principal) > 0.05:
        raise ValueError(
            f"La somme des échéances ({money(total)}) doit être égale au montant demandé ({money(principal)})."
        )

    lt, it, mt = _table("loans"), _table("loan_installments"), _table("members")
    first_due = normalized[0][1]
    with db() as con:
        active_clause = "COALESCE(active, TRUE)=TRUE" if use_supabase() else "COALESCE(active, 1)=1"
        member = con.execute(
            f"SELECT id FROM {mt} WHERE id=? AND {active_clause} LIMIT 1", (member_id,)
        ).fetchone()
        if not member:
            raise ValueError("Votre compte membre n'est pas actif.")

        if use_supabase():
            cur = con.execute(
                f"""INSERT INTO {lt}
                    (member_id, loan_date, principal, interest_rate, total_due,
                     duration_months, first_due_date, status, note,
                     total_interest_rate, installments_count, admin_approved,
                     admin_approval_reason, admin_approved_at)
                    VALUES (?, ?, ?, 0, ?, ?, ?, 'Demande membre', ?, 0, ?, FALSE, NULL, NULL)
                    RETURNING id""",
                (member_id, loan_date.isoformat(), principal, principal, len(normalized),
                 first_due.isoformat(), str(note or '').strip(), len(normalized)),
            )
            row = cur.fetchone()
            loan_id = safe_int_id(row["id"]) if row else None
        else:
            cur = con.execute(
                f"""INSERT INTO {lt}
                    (member_id, loan_date, principal, interest_rate, total_due,
                     duration_months, first_due_date, status, note,
                     admin_approved, admin_approval_reason, admin_approved_at)
                    VALUES (?, ?, ?, 0, ?, ?, ?, 'Demande membre', ?, 0, NULL, NULL)""",
                (member_id, loan_date.isoformat(), principal, principal, len(normalized),
                 first_due.isoformat(), str(note or '').strip()),
            )
            loan_id = safe_int_id(cur.lastrowid)
        if loan_id is None:
            raise RuntimeError("Impossible de créer la demande d'emprunt.")
        for idx, due_date, amount in normalized:
            con.execute(
                f"INSERT INTO {it}(loan_id, installment_number, due_date, amount_due, amount_paid) VALUES (?, ?, ?, ?, 0)",
                (loan_id, idx, due_date.isoformat(), round(amount, 2)),
            )
        con.commit()
    refresh_application_data()
    audit_log("Demande d'emprunt soumise", "loan", loan_id, f"Membre {member_id}; montant {money(principal)}; échéances {len(normalized)}")
    try:
        member_row = read_sql(f"SELECT full_name, phone FROM {mt} WHERE id=? LIMIT 1", [member_id])
        member_name = str(member_row.iloc[0]["full_name"]) if not member_row.empty else f"Membre #{member_id}"
        member_phone = str(member_row.iloc[0]["phone"] or "") if not member_row.empty else ""
    except Exception:
        member_name = f"Membre #{member_id}"
        member_phone = ""
    notify_admin_whatsapp(
        "Nouvelle demande de prêt",
        f"Demande #{loan_id}\nMembre : {member_name}\nTéléphone : {member_phone or 'non renseigné'}\nMontant : {money(principal)}\nÉchéances : {len(normalized)}\nMotif : {str(note or '').strip() or 'non renseigné'}\n\nConnectez-vous à l'application pour examiner la demande.",
    )
    return loan_id


def member_loan_requests(member_id=None):
    """Liste les demandes d'emprunt qui ne sont pas encore des prêts confirmés."""
    lt, mt = _table("loans"), _table("members")
    query = f"""SELECT l.id,l.member_id,m.full_name,l.loan_date,l.principal,l.total_due,
                       l.duration_months,l.first_due_date,l.status,l.note,
                       l.admin_approval_reason,l.admin_approved_at
                FROM {lt} l JOIN {mt} m ON m.id=l.member_id
                WHERE l.status IN ('Demande membre','Bloqué par un veto')"""
    params = []
    if member_id is not None:
        query += " AND l.member_id=?"
        params.append(int(member_id))
    query += " ORDER BY l.loan_date DESC,l.id DESC"
    return read_sql(query, params)


def admin_review_member_loan_request(loan_id, decision, approval_action=None, justification=""):
    """
    Applique la nouvelle chaîne de décision administrative.

    Décision administrative :
      - Désapprouvé -> justification obligatoire -> Refusé définitif.
      - Approuvé -> soit Soumettre aux votes, soit Approbation exceptionnelle.

    Les bulletins de vote ne sont créés que lors d'une vraie soumission aux votes.
    """
    loan_id = safe_int_id(loan_id)
    decision = str(decision or "").strip()
    approval_action = str(approval_action or "").strip()
    justification = str(justification or "").strip()
    if loan_id is None:
        raise ValueError("Demande invalide.")
    if decision not in {"Désapprouvé", "Approuvé"}:
        raise ValueError("Décision administrative invalide.")
    if decision == "Approuvé" and approval_action not in {"Soumettre aux votes", "Approbation exceptionnelle"}:
        raise ValueError("Choisissez l'action à effectuer après l'approbation administrative.")

    # Migration de sécurité juste avant toute écriture administrative.
    # Cela corrige les bases Supabase créées avec une ancienne version du code,
    # même si init_db() a déjà été mis en cache par Streamlit.
    ensure_loan_admin_columns()

    lt, vt = _table("loans"), _table("loan_votes")
    with db() as con:
        row = con.execute(
            f"SELECT id,status FROM {lt} WHERE id=? LIMIT 1", (loan_id,)
        ).fetchone()
        if not row:
            raise ValueError("Demande introuvable.")
        current_status = str(row["status"] or "")
        if current_status not in {"Demande membre", "Bloqué par un veto"}:
            raise ValueError("Cette demande n'est plus disponible pour une décision administrative.")

        if decision == "Désapprouvé":
            if not justification:
                raise ValueError("La justification est obligatoire pour une décision désapprouvée.")
            con.execute(
                f"""UPDATE {lt}
                    SET status='Refusé', admin_approved=FALSE,
                        admin_approval_reason=?, admin_approved_at={"NOW()" if use_supabase() else "datetime('now')"},
                        admin_approval_mode='desapprouve'
                    WHERE id=?""",
                (justification, loan_id),
            )
        elif approval_action == "Approbation exceptionnelle":
            if not justification:
                raise ValueError("Le motif est obligatoire pour une approbation exceptionnelle.")
            if use_supabase():
                con.execute(
                    f"""UPDATE {lt}
                        SET status='Confirmé', admin_approved=TRUE,
                            admin_approval_reason=?, admin_approved_at=NOW(),
                            admin_approval_mode='exceptionnelle'
                        WHERE id=?""",
                    (justification, loan_id),
                )
            else:
                con.execute(
                    f"""UPDATE {lt}
                        SET status='Confirmé', admin_approved=1,
                            admin_approval_reason=?, admin_approved_at=datetime('now'),
                            admin_approval_mode='exceptionnelle'
                        WHERE id=?""",
                    (justification, loan_id),
                )
        else:
            # Approbation administrative + seconde validation par les membres.
            if use_supabase():
                con.execute(
                    f"""UPDATE {lt}
                        SET status='En attente de validation', admin_approved=TRUE,
                            admin_approval_reason=?, admin_approved_at=NOW(),
                            admin_approval_mode='votes'
                        WHERE id=?""",
                    (justification or "Demande approuvée par l'administration et soumise aux votes.", loan_id),
                )
                # Une nouvelle soumission après veto constitue un nouveau tour de vote.
                con.execute(f"DELETE FROM {vt} WHERE loan_id=?", (loan_id,))
            else:
                con.execute(
                    f"""UPDATE {lt}
                        SET status='En attente de validation', admin_approved=1,
                            admin_approval_reason=?, admin_approved_at=datetime('now'),
                            admin_approval_mode='votes'
                        WHERE id=?""",
                    (justification or "Demande approuvée par l'administration et soumise aux votes.", loan_id),
                )
                con.execute(f"DELETE FROM {vt} WHERE loan_id=?", (loan_id,))
        con.commit()

    if decision == "Approuvé" and approval_action == "Soumettre aux votes":
        # C'est le seul endroit du circuit administratif qui crée les bulletins.
        ensure_loan_votes(loan_id)
    refresh_application_data()
    audit_log("Décision administrative sur une demande d'emprunt", "loan", loan_id, f"Décision={decision}; mode={approval_action or 'désapprouvé'}; justification enregistrée={'oui' if justification else 'non'}")



def request_installments(loan_id):
    """Retourne l'échéancier proposé pour une demande membre."""
    return get_installments(loan_id)


def member_account_page(member_id):
    data = member_account_data(member_id)
    if data["member"].empty:
        st.error("Compte membre introuvable.")
        return
    name = str(data["member"].iloc[0]["full_name"])
    brand_hero("Mon espace membre", f"Bienvenue {name}. Retrouvez vos opérations, vos demandes d'emprunt, vos rappels et les validations.", compact=True)

    contribution_state = monthly_contribution_status(member_id)
    reminders = get_member_reminders(member_id)
    messages = get_member_messages(member_id)
    votes = loan_votes_for_member(member_id)

    # Navigation fixe : la sélection de la barre latérale pilote la section affichée.
    requested_section = st.session_state.get("member_requested_section", "member_home")
    section_titles = {
        "member_home": "🏠 Tableau de bord", "member_tab_1": "💰 Mes cotisations", "member_tab_2": "💳 Mes emprunts",
        "member_tab_3": "📅 Mes échéances", "member_tab_4": "📝 Demander un emprunt",
        "member_tab_5": "🔔 Mes rappels", "member_tab_6": "💬 Messages & réclamations",
        "member_tab_7": "🗳️ Votes / droit de veto", "member_tab_8": "🔐 Mon accès",
        "member_guide": "❓ Guide d'utilisation"
    }
    st.markdown(f'<div class="section-title">{section_titles.get(requested_section, "Mon espace membre")}</div>', unsafe_allow_html=True)
    if requested_section == "member_home":
        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Total cotisé", money(data["total_contributed"]))
        c2.metric("Total emprunté", money(data["total_borrowed"]))
        c3.metric("Remboursements reçus", money(data["total_received"]))
        c4.metric("Reste à payer", money(data["outstanding"]))
        c5.metric(f"Cotisation {contribution_state['month']}", contribution_state["status"])
        if contribution_state["status"] == "À jour":
            st.success(f"✅ Vous êtes à jour pour {contribution_state['month']} : {money(contribution_state['paid'])} versés sur {money(contribution_state['target'])}.")
        elif contribution_state["status"] == "Non à jour":
            st.warning(f"⚠️ Cotisation {contribution_state['month']} : {money(contribution_state['paid'])} versés sur {money(contribution_state['target'])}. Il reste {money(max(contribution_state['target']-contribution_state['paid'],0))}.")
        else:
            st.info("ℹ️ Aucun objectif mensuel n'est actuellement défini pour votre compte.")
    if requested_section == "member_tab_1":
        st.dataframe(data["contributions"], use_container_width=True, hide_index=True)
    if requested_section == "member_tab_2":
        if data["loans"].empty:
            st.info("Aucun emprunt confirmé.")
        else:
            st.dataframe(data["loans"], use_container_width=True, hide_index=True)

            # L'avis administratif reste visible même après confirmation du prêt.
            if "admin_approval_reason" in data["loans"].columns:
                admin_loans = data["loans"][data["loans"]["admin_approval_reason"].fillna("").astype(str).str.strip() != ""]
                if not admin_loans.empty:
                    st.subheader("👤 Avis de l'administration")
                    for _, loan in admin_loans.iterrows():
                        reason = str(loan.get("admin_approval_reason") or "").strip()
                        if not reason:
                            continue
                        if bool(loan.get("admin_approved") or False):
                            st.success(f"**Emprunt #{int(loan['id'])} — Décision administrative :** {reason}")
                        else:
                            st.info(f"**Emprunt #{int(loan['id'])} — Avis / remarque administrative :** {reason}")
                        if loan.get("admin_approved_at"):
                            st.caption(f"Décision enregistrée le : {loan['admin_approved_at']}")
        if not data["requests"].empty:
            st.subheader("📨 État de mes demandes d'emprunt")
            for _, req in data["requests"].iterrows():
                with st.container(border=True):
                    st.markdown(f"**Demande #{int(req['id'])} — {money(req['principal'])} — {req['status']}**")
                    st.caption(f"Soumise le : {req['loan_date']} · {int(req['duration_months'])} échéance(s)")
                    reason = str(req.get("admin_approval_reason") or "").strip()
                    if reason:
                        if str(req.get("status") or "") == "Refusé":
                            st.error(f"👤 **Avis de l'administration :** {reason}")
                        else:
                            st.info(f"👤 **Avis de l'administration :** {reason}")
                    rdf = request_installments(int(req["id"]))
                    if not rdf.empty:
                        show = rdf.rename(columns={"installment_number":"Échéance #","due_date":"Date prévue","amount_due":"Somme prévue"})
                        show["Somme prévue"] = show["Somme prévue"].map(money)
                        st.dataframe(show[["Échéance #","Date prévue","Somme prévue"]], use_container_width=True, hide_index=True)

    if requested_section == "member_tab_3":
        st.dataframe(data["installments"], use_container_width=True, hide_index=True)

    if requested_section == "member_tab_4":
        st.subheader("📄 Soumettre une demande d'emprunt")
        st.info("Proposez le montant que vous souhaitez emprunter ainsi que les dates et sommes de chaque échéance. L'administration examinera votre proposition. Si elle l'approuve, elle choisira explicitement soit une soumission aux votes, soit une approbation exceptionnelle sans vote.")
        with st.form("member_loan_request_form"):
            request_amount = st.number_input("Montant souhaité", min_value=1.0, step=1000.0, key="member_request_amount")
            request_count = st.number_input("Nombre d'échéances", min_value=1, max_value=60, value=1, step=1, key="member_request_count")
            request_start = st.date_input("Date de la première échéance", value=date.today(), key="member_request_start")
            request_note = st.text_area("Motif / remarque (facultatif)", key="member_request_note", height=90)
            st.markdown("**Échéancier proposé**")
            installment_inputs = []
            default_each = request_amount / max(int(request_count), 1)
            for i in range(int(request_count)):
                dcol, acol = st.columns(2)
                with dcol:
                    dval = st.date_input(f"Échéance #{i+1} — date", value=add_months(request_start, i), key=f"member_req_date_{i}")
                with acol:
                    if i == int(request_count) - 1:
                        prior_key = f"member_req_amount_prior_{i}"
                    aval = st.number_input(f"Échéance #{i+1} — somme", min_value=0.01, value=float(round(default_each, 2)), step=500.0, key=f"member_req_amount_{i}")
                installment_inputs.append({"due_date": dval, "amount": aval})
            submit_request = st.form_submit_button("📨 Envoyer ma demande à l'administration", type="primary")
            if submit_request:
                try:
                    loan_id = submit_member_loan_request(member_id, date.today(), request_amount, installment_inputs, request_note)
                    st.success(f"Demande #{loan_id} envoyée à l'administration. Elle reste en attente de décision tant qu'elle n'est pas validée.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))

        st.divider()
        st.subheader("📌 Mes demandes en cours")
        current_requests = member_loan_requests(member_id)
        if current_requests.empty:
            st.info("Aucune demande d'emprunt en attente.")
        else:
            for _, req in current_requests.iterrows():
                st.write(f"**#{int(req['id'])} — {money(req['principal'])} — {req['status']}**")
                current_reason = str(req.get('admin_approval_reason') or '').strip()
                if current_reason:
                    st.caption(f"👤 Avis de l'administration : {current_reason}")

    if requested_section == "member_tab_5":
        if reminders.empty:
            st.info("Aucun rappel pour le moment.")
        else:
            for _, r in reminders.iterrows():
                with st.container(border=True):
                    st.markdown(f"**{r['title']}**")
                    if pd.notna(r.get("due_date")) and str(r.get("due_date")):
                        st.caption(f"Échéance : {r['due_date']}")
                    st.write(str(r["message"]))
                    if bool(r.get("whatsapp_sent")):
                        st.caption("📱 Rappel également envoyé sur WhatsApp.")

    if requested_section == "member_tab_6":
        st.subheader("✉️ Écrire à l'administration")
        with st.form("member_message_form"):
            subject = st.text_input("Objet", placeholder="Question, remarque, demande...")
            msg_type = st.selectbox("Type", ["Message", "Réclamation"])
            message = st.text_area("Votre message", height=150)
            attachment = st.file_uploader("📎 Joindre une photo, un PDF ou un document Word (facultatif, 10 Mo max)", type=["png", "jpg", "jpeg", "webp", "pdf", "doc", "docx"], key="member_message_attachment")
            send = st.form_submit_button("📨 Envoyer")
            if send:
                try:
                    attachment_bytes = attachment.getvalue() if attachment is not None else None
                    send_member_message_to_admin(member_id, subject, message, "reclamation" if msg_type == "Réclamation" else "message", attachment_name=attachment.name if attachment is not None else None, attachment_mime=attachment.type if attachment is not None else None, attachment_data=attachment_bytes)
                    st.success("Votre message a été transmis à l'administration.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))

        st.divider()
        st.subheader("📥 Échanges avec l'administration")
        if messages.empty:
            st.info("Aucun échange.")
        else:
            for _, r in messages.iterrows():
                sender = "👨‍💼 Administration" if r["sender_role"] == "admin" else "👤 Vous"
                label = "Réclamation" if r["message_type"] == "reclamation" else "Message"
                st.markdown(f"**{sender} — {label} — {r['subject'] or 'Sans objet'}**")
                st.write(str(r["message"]))
                if r.get("attachment_name") and r.get("attachment_data") is not None:
                    _att_data = r.get("attachment_data")
                    if isinstance(_att_data, memoryview):
                        _att_data = _att_data.tobytes()
                    elif not isinstance(_att_data, (bytes, bytearray)):
                        try: _att_data = bytes(_att_data)
                        except Exception: _att_data = None
                    if _att_data:
                        st.download_button("📎 Télécharger la pièce jointe", data=_att_data, file_name=str(r.get("attachment_name")), mime=str(r.get("attachment_mime") or "application/octet-stream"), key=f"member_attachment_{int(r['id'])}")
                st.caption(str(r["created_at"]))
                if not bool(r["is_read"]):
                    mark_message_read(r["id"])

    if requested_section == "member_tab_7":
        st.info("Chaque membre actif, sauf le bénéficiaire, dispose d'un vote sur les prêts soumis. Un veto bloque la confirmation du prêt.")
        if votes.empty:
            st.success("Aucun prêt d'un autre membre ne vous attend actuellement.")
        else:
            for _, r in votes.iterrows():
                with st.container(border=True):
                    st.markdown(f"**Prêt #{int(r['loan_id'])} — {r['borrower_name']} — {money(r['principal'])}**")
                    st.caption(f"Date : {r['loan_date']} · Statut : {r['status']}")
                    current = str(r["decision"])
                    if current == "En attente":
                        with st.form(f"vote_form_{int(r['loan_id'])}"):
                            decision = st.radio("Votre décision", ["Approuvé", "Veto"], horizontal=True)
                            comment = st.text_area("Commentaire (facultatif)", height=90)
                            vote_btn = st.form_submit_button("Valider mon vote", type="primary")
                            if vote_btn:
                                try:
                                    new_status = cast_loan_vote(int(r["loan_id"]), member_id, decision, comment)
                                    st.success(f"Vote enregistré. Statut du prêt : {new_status}.")
                                    st.rerun()
                                except Exception as exc:
                                    st.error(str(exc))
                    else:
                        icon = "🛑" if current == "Veto" else "✅"
                        st.write(f"{icon} Votre vote : **{current}**")
                        if r.get("comment"):
                            st.caption(f"Commentaire : {r['comment']}")

    if requested_section == "member_guide":
        st.subheader("❓ Guide d'utilisation")
        st.markdown("""
        ### Bien utiliser votre espace membre
        1. **Mes cotisations** — vérifiez vos versements et votre situation mensuelle.
        2. **Mes emprunts** — consultez uniquement vos emprunts confirmés et les avis administratifs associés.
        3. **Mes échéances** — consultez les montants prévus, payés et restant à payer.
        4. **Demander un emprunt** — indiquez le montant demandé puis proposez chaque date et montant d'échéance.
        5. **Mes rappels** — retrouvez les rappels liés à vos cotisations et remboursements.
        6. **Messages & réclamations** — écrivez à l'administration et récupérez ses réponses/pièces jointes.
        7. **Votes / droit de veto** — lorsqu'un prêt vous est soumis, choisissez **Approuvé** ou **Veto**, puis validez votre vote.
        8. **Mon accès** — changez vos identifiants uniquement après avoir confirmé votre mot de passe actuel.
        
        **Sécurité :** vous ne pouvez consulter que les données liées à votre propre compte membre.
        """)

    if requested_section == "member_tab_8":
        st.subheader("🔐 Modifier mes identifiants")
        st.info("Pour changer vous-même votre accès, vous devez d'abord confirmer votre mot de passe actuel. Votre nouvel identifiant doit être unique.")
        current_username = str(data["member"].iloc[0].get("member_username") or "")
        st.caption(f"Identifiant actuel : **{current_username or 'non défini'}**")
        with st.form("member_change_credentials_form"):
            current_password = st.text_input("Mot de passe actuel", type="password", key="member_current_password")
            new_username = st.text_input("Nouvel identifiant", value=current_username, key="member_new_username")
            new_password = st.text_input("Nouveau mot de passe", type="password", key="member_new_password")
            confirm_password = st.text_input("Confirmer le nouveau mot de passe", type="password", key="member_confirm_password")
            change_access = st.form_submit_button("🔒 Enregistrer mon nouvel accès", type="primary")
            if change_access:
                if new_password != confirm_password:
                    st.error("Les deux nouveaux mots de passe ne correspondent pas.")
                else:
                    try:
                        change_member_credentials(member_id, current_password, new_username, new_password)
                        st.session_state.user["member_username"] = new_username.strip()
                        st.success("Votre identifiant et votre mot de passe ont été modifiés avec succès.")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))


# ============================================================
# MEMBRES
# ============================================================

def _clean_members_df(df):
    """Nettoie les lignes membres corrompues sans supprimer les vrais membres."""
    expected = [
        "id", "full_name", "phone", "monthly_target", "notes",
        "active", "member_username", "member_login_active", "created_at"
    ]
    if df is None or df.empty:
        return pd.DataFrame(columns=expected)

    df = df.copy()
    for col in expected:
        if col not in df.columns:
            df[col] = None

    def norm(v):
        if v is None:
            return ""
        try:
            if pd.isna(v):
                return ""
        except Exception:
            pass
        return str(v).strip().lower()

    # Supprime les anciennes lignes qui correspondent littéralement aux
    # noms de colonnes (visible dans Supabase : id/full_name/phone/...).
    bad_header_rows = (
        df["full_name"].map(norm).isin({"", "full_name", "nom complet", "nom_complet"})
        & df["phone"].map(norm).isin({"", "phone", "telephone", "téléphone"})
        & df["notes"].map(norm).isin({"", "notes", "note"})
    )

    # Une ligne sans nom ne doit jamais être proposée comme membre.
    missing_name = df["full_name"].map(norm).eq("")
    df = df.loc[~(bad_header_rows | missing_name)].copy()

    if df.empty:
        return pd.DataFrame(columns=expected)

    df["full_name"] = df["full_name"].astype(str).str.strip()
    df["phone"] = df["phone"].fillna("").astype(str).str.strip()
    return df.sort_values("full_name", kind="stable").reset_index(drop=True)


def build_member_options(df, include_phone=True):
    """Construit des choix stables et uniques : le nom affiché n'est jamais la clé DB."""
    options = {}
    if df is None or df.empty:
        return options

    for _, row in df.iterrows():
        member_id = safe_int_id(row.get("id"))
        name = str(row.get("full_name") or "").strip()
        if member_id is None or not name:
            continue
        phone = str(row.get("phone") or "").strip()
        label = f"{name} — {phone}" if include_phone and phone else name
        # L'ID rend le libellé unique même si deux membres ont le même nom/téléphone.
        label = f"{label} · ID {member_id}"
        options[label] = member_id
    return options


def refresh_application_data():
    """Force Streamlit à relire les données Supabase immédiatement."""
    try:
        member_account_data_cached.clear()
    except Exception:
        pass


def get_members(active_only=False):
    """
    Lecture fraîche des membres depuis la base réellement utilisée.
    Important : cette fonction n'est pas mise en cache, afin qu'un membre
    ajouté dans Supabase apparaisse immédiatement après le rerun Streamlit.
    """
    table = "public.members" if use_supabase() else "members"

    if use_supabase():
        active_clause = "WHERE active IS NOT FALSE" if active_only else ""
    else:
        active_clause = "WHERE COALESCE(active, 1)=1" if active_only else ""

    query = f"""
        SELECT
            id,
            full_name,
            phone,
            monthly_target,
            notes,
            active,
            member_username,
            member_login_active,
            created_at
        FROM {table}
        {active_clause}
        ORDER BY lower(COALESCE(full_name, '')), id
    """

    return _clean_members_df(read_sql(query))


def add_member(name, phone, target, notes):
    """Ajoute un membre et vérifie immédiatement qu'il est réellement présent."""
    clean_name = str(name or '').strip()
    clean_phone = normalize_phone(phone)
    clean_notes = str(notes or '').strip()

    if not clean_name:
        raise ValueError("Le nom complet du membre est obligatoire.")
    if not clean_phone or len(clean_phone) != 12 or not clean_phone.startswith(COUNTRY_CODE):
        raise ValueError("Le numéro WhatsApp doit être un numéro sénégalais valide de 9 chiffres.")

    target_value = float(target or 0)
    if target_value < 0:
        raise ValueError("L'objectif mensuel ne peut pas être négatif.")

    table = 'public.members' if use_supabase() else 'members'
    with db() as con:
        existing_rows = con.execute(
            f"SELECT id, full_name, phone FROM {table} WHERE lower(trim(full_name))=lower(trim(?))",
            (clean_name,),
        ).fetchall()
        for existing in existing_rows:
            if normalize_phone(existing.get('phone') if hasattr(existing, 'get') else existing['phone']) == clean_phone:
                raise ValueError(f"Ce membre existe déjà (ID {existing['id']}).")

        if use_supabase():
            row = con.execute(
                f"""
                INSERT INTO {table}
                    (full_name, phone, monthly_target, notes, active, member_login_active)
                VALUES (?, ?, ?, ?, TRUE, FALSE)
                RETURNING id, full_name, phone, monthly_target, notes, active, created_at
                """,
                (clean_name, clean_phone, target_value, clean_notes),
            ).fetchone()
            new_id = safe_int_id(row.get('id') if row else None)
        else:
            cursor = con.execute(
                f"""INSERT INTO {table}
                    (full_name, phone, monthly_target, notes, active, member_login_active)
                   VALUES (?, ?, ?, ?, 1, 0)""",
                (clean_name, clean_phone, target_value, clean_notes),
            )
            new_id = safe_int_id(cursor.lastrowid)

        if new_id is None:
            raise RuntimeError("Le membre n'a pas pu être créé dans la base de données.")

        verify = con.execute(
            f"SELECT id FROM {table} WHERE id=? LIMIT 1",
            (new_id,),
        ).fetchone()
        if not verify:
            raise RuntimeError("La base n'a pas confirmé l'enregistrement du membre.")

        con.commit()
    refresh_application_data()
    audit_log("Création d'un membre", "member", new_id, f"Membre: {clean_name}")
    return new_id


def update_member(member_id, name, phone, target, notes, active):
    member_id = safe_int_id(member_id)
    if member_id is None:
        raise ValueError("Identifiant membre invalide.")

    clean_name = str(name or '').strip()
    clean_phone = normalize_phone(phone)
    if not clean_name:
        raise ValueError("Le nom complet du membre est obligatoire.")
    if not clean_phone or len(clean_phone) != 12 or not clean_phone.startswith(COUNTRY_CODE):
        raise ValueError("Le numéro WhatsApp doit être un numéro sénégalais valide de 9 chiffres.")

    table = 'public.members' if use_supabase() else 'members'
    with db() as con:
        if use_supabase():
            row = con.execute(
                f"""UPDATE {table}
                    SET full_name=?, phone=?, monthly_target=?, notes=?, active=?
                    WHERE id=?
                    RETURNING id""",
                (clean_name, clean_phone, float(target or 0), str(notes or '').strip(), bool(active), member_id),
            ).fetchone()
            updated_id = safe_int_id(row.get('id') if row else None)
        else:
            cursor = con.execute(
                f"""UPDATE {table}
                    SET full_name=?, phone=?, monthly_target=?, notes=?, active=?
                    WHERE id=?""",
                (clean_name, clean_phone, float(target or 0), str(notes or '').strip(), int(bool(active)), member_id),
            )
            updated_id = member_id if cursor.rowcount else None

        if updated_id is None:
            raise ValueError("Membre introuvable.")
        con.commit()
        member_account_data_cached.clear()
        return updated_id


def delete_member(member_id):
    """Supprime un membre et toutes ses données directement rattachées."""
    member_id = safe_int_id(member_id)
    if member_id is None:
        raise ValueError("Identifiant membre invalide.")
    mt = _table("members")
    tables = [
        _table("contributions"),
        _table("loan_votes"),
        _table("loan_installments"),
        _table("loans"),
        _table("member_messages"),
        _table("member_reminders"),
        _table("member_access_requests"),
    ]
    with db() as con:
        member = con.execute(f"SELECT id, full_name FROM {mt} WHERE id=? LIMIT 1", (member_id,)).fetchone()
        if not member:
            raise ValueError("Membre introuvable.")
        # Suppression explicite des dépendances pour rester fiable même si
        # une ancienne base n'a pas les mêmes règles ON DELETE CASCADE.
        # Les demandes d'accès peuvent rester comme historique anonymisé.
        con.execute(f"DELETE FROM {tables[0]} WHERE member_id=?", (member_id,))
        con.execute(f"DELETE FROM {tables[2]} WHERE loan_id IN (SELECT id FROM {tables[3]} WHERE member_id=?)", (member_id,))
        con.execute(f"DELETE FROM {tables[1]} WHERE voter_member_id=?", (member_id,))
        con.execute(f"DELETE FROM {tables[1]} WHERE loan_id IN (SELECT id FROM {tables[3]} WHERE member_id=?)", (member_id,))
        con.execute(f"DELETE FROM {tables[3]} WHERE member_id=?", (member_id,))
        con.execute(f"DELETE FROM {tables[4]} WHERE member_id=? OR sender_member_id=?", (member_id, member_id))
        con.execute(f"DELETE FROM {tables[5]} WHERE member_id=?", (member_id,))
        con.execute(f"UPDATE {tables[6]} SET member_id=NULL WHERE member_id=?", (member_id,))
        con.execute(f"DELETE FROM {mt} WHERE id=?", (member_id,))
        con.commit()
    try:
        member_account_data_cached.clear()
    except Exception:
        pass
    refresh_application_data()



# ============================================================
# COTISATIONS
# ============================================================

def add_contribution(member_id, payment_date, amount, note):
    member_id = safe_int_id(member_id)
    amount = float(amount)
    if member_id is None:
        raise ValueError('Membre invalide.')
    if amount <= 0:
        raise ValueError('Le montant de la cotisation doit être supérieur à 0.')
    mt = 'public.members' if use_supabase() else 'members'
    ct = 'public.contributions' if use_supabase() else 'contributions'
    with db() as con:
        member = con.execute(f'SELECT id, full_name FROM {mt} WHERE id=? LIMIT 1', (member_id,)).fetchone()
        if not member:
            raise ValueError('Le membre sélectionné est introuvable dans la base utilisée par l’application.')
        if use_supabase():
            row = con.execute(f"INSERT INTO {ct}(member_id,payment_date,amount,month_label,note) VALUES (?,?,?,?,?) RETURNING id", (member_id,payment_date.isoformat(),amount,month_label(payment_date),str(note or '').strip())).fetchone()
            contribution_id = safe_int_id(row.get('id') if row else None)
        else:
            cur = con.execute(f"INSERT INTO {ct}(member_id,payment_date,amount,month_label,note) VALUES (?,?,?,?,?)", (member_id,payment_date.isoformat(),amount,month_label(payment_date),str(note or '').strip()))
            contribution_id = safe_int_id(cur.lastrowid)
        if contribution_id is None:
            raise RuntimeError('La cotisation a été écrite mais son identifiant n’a pas pu être récupéré.')
        verify = con.execute(f'SELECT id FROM {ct} WHERE id=? LIMIT 1', (contribution_id,)).fetchone()
        if not verify:
            raise RuntimeError('La base n’a pas confirmé la cotisation.')
        con.commit()
    refresh_application_data()
    audit_log("Création d'une cotisation", "contribution", contribution_id, f"Montant: {money(amount)}")
    return contribution_id


def update_contribution(contribution_id, payment_date, amount, note):
    contribution_id = safe_int_id(contribution_id)
    amount = float(amount)
    if contribution_id is None or amount <= 0:
        raise ValueError("Cotisation ou montant invalide.")
    table = 'public.contributions' if use_supabase() else 'contributions'
    with db() as con:
        cur = con.execute(
            f"UPDATE {table} SET payment_date=?, amount=?, month_label=?, note=? WHERE id=?",
            (payment_date.isoformat(), amount, month_label(payment_date), str(note or '').strip(), contribution_id)
        )
        if cur.rowcount == 0:
            raise ValueError("Cotisation introuvable.")
        con.commit()
    refresh_application_data()
    audit_log("Modification d'une cotisation", "contribution", contribution_id, f"Montant: {money(amount)}")


def delete_contribution(contribution_id):
    contribution_id = safe_int_id(contribution_id)
    if contribution_id is None:
        raise ValueError("Cotisation invalide.")
    table = 'public.contributions' if use_supabase() else 'contributions'
    with db() as con:
        con.execute(f"DELETE FROM {table} WHERE id=?", (contribution_id,))
        con.commit()
    refresh_application_data()

def _clean_contributions_df(df):
    """Nettoie les éventuelles lignes d'en-tête importées par erreur."""
    columns = [
        "id", "member_id", "full_name", "payment_date",
        "month_label", "amount", "note"
    ]
    if df is None or df.empty:
        return pd.DataFrame(columns=columns)

    df = df.copy()
    for col in columns:
        if col not in df.columns:
            df[col] = None

    def norm(value):
        if value is None:
            return ""
        try:
            if pd.isna(value):
                return ""
        except Exception:
            pass
        return str(value).strip().lower()

    # Cette ligne apparaît lorsque les noms de colonnes ont été enregistrés
    # accidentellement comme une vraie cotisation. Elle ne doit jamais être
    # affichée comme une cotisation réelle.
    bad_header = (
        df["id"].map(norm).eq("id")
        & df["member_id"].map(norm).eq("member_id")
        & df["full_name"].map(norm).eq("full_name")
        & df["payment_date"].map(norm).eq("payment_date")
        & df["month_label"].map(norm).eq("month_label")
        & df["amount"].map(norm).eq("amount")
        & df["note"].map(norm).eq("note")
    )
    df = df.loc[~bad_header].copy()

    # Une cotisation doit obligatoirement être rattachée à un membre réel.
    valid_member_ids = set()
    try:
        members_df = get_members(False)
        valid_member_ids = {
            mid for mid in (safe_int_id(v) for v in members_df["id"].tolist())
            if mid is not None
        }
    except Exception:
        valid_member_ids = set()

    if valid_member_ids:
        parsed_ids = df["member_id"].map(safe_int_id)
        df = df.loc[parsed_ids.isin(valid_member_ids)].copy()
        df["member_id"] = parsed_ids.loc[df.index].astype(int)

    df["full_name"] = df["full_name"].fillna("").astype(str).str.strip()
    df["payment_date"] = df["payment_date"].fillna("").astype(str).str.strip()
    df["month_label"] = df["month_label"].fillna("").astype(str).str.strip()
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce").fillna(0)
    df["note"] = df["note"].fillna("").astype(str)

    return df.reset_index(drop=True)


def contributions(member_id=None):
    ct = 'public.contributions' if use_supabase() else 'contributions'
    mt = 'public.members' if use_supabase() else 'members'
    query = f"SELECT c.id,c.member_id,m.full_name,c.payment_date,c.month_label,c.amount,c.note FROM {ct} c LEFT JOIN {mt} m ON m.id=c.member_id"
    params=[]
    if member_id is not None:
        query += ' WHERE c.member_id=?'
        params.append(int(member_id))
    query += ' ORDER BY c.payment_date DESC,c.id DESC'
    return _clean_contributions_df(read_sql(query, params))


# ============================================================
# EMPRUNTS
# ============================================================

def create_loan(
    member_id, loan_date, principal, rate, duration, first_due_date, note
):
    member_id = safe_int_id(member_id)
    principal = float(principal)
    rate = float(rate)
    duration = int(duration)

    if member_id is None:
        raise ValueError("Membre invalide.")
    if principal <= 0:
        raise ValueError("Le montant du prêt doit être supérieur à 0.")
    if rate < 0:
        raise ValueError("Le taux ne peut pas être négatif.")
    if duration < 1 or duration > 60:
        raise ValueError("Le nombre d'échéances doit être compris entre 1 et 60.")

    total_due = principal * (1 + rate / 100.0)
    installment = total_due / duration

    with db() as con:
        member_table = 'public.members' if use_supabase() else 'members'
        active_clause = "COALESCE(active, TRUE)=TRUE" if use_supabase() else "COALESCE(active, 1)=1"
        member = con.execute(
            f"SELECT id FROM {member_table} WHERE id=? AND {active_clause} LIMIT 1",
            (member_id,),
        ).fetchone()
        if not member:
            raise ValueError("Le membre sélectionné n'existe pas ou est inactif.")

        if use_supabase():
            cursor = con.execute(
                """
                INSERT INTO public.loans(
                    member_id, loan_date, principal, interest_rate, total_due,
                    duration_months, first_due_date, status, note,
                    total_interest_rate, installments_count
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'Actif', ?, ?, ?)
                RETURNING id
                """,
                (member_id, loan_date.isoformat(), principal, rate, total_due, duration,
                 first_due_date.isoformat(), str(note or '').strip(), rate, duration),
            )
            loan_row = cursor.fetchone()
            loan_id = safe_int_id(loan_row['id']) if loan_row else None
        else:
            cursor = con.execute(
                """
                INSERT INTO loans(
                    member_id, loan_date, principal, interest_rate, total_due,
                    duration_months, first_due_date, status, note
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'Actif', ?)
                """,
                (member_id, loan_date.isoformat(), principal, rate, total_due, duration,
                 first_due_date.isoformat(), str(note or '').strip()),
            )
            loan_id = safe_int_id(cursor.lastrowid)

        if loan_id is None:
            raise RuntimeError("Impossible de récupérer l'identifiant du prêt créé.")

        installment_table = 'public.loan_installments' if use_supabase() else 'loan_installments'
        for i in range(duration):
            due_date = add_months(first_due_date, i)
            amount = total_due - installment * (duration - 1) if i == duration - 1 else installment
            con.execute(
                f"""INSERT INTO {installment_table}(
                    loan_id, installment_number, due_date, amount_due, amount_paid
                ) VALUES (?, ?, ?, ?, 0)""",
                (loan_id, i + 1, due_date.isoformat(), round(amount, 2)),
            )

        con.commit()
        loan_table = 'public.loans' if use_supabase() else 'loans'
        verify = con.execute(f"SELECT id FROM {loan_table} WHERE id=? LIMIT 1", (loan_id,)).fetchone()
        if not verify:
            raise RuntimeError('La base n’a pas confirmé le prêt.')
    # Un prêt créé directement par l'administration reste un prêt administratif
    # classique. Aucun bulletin n'est créé implicitement.
    refresh_application_data()
    audit_log("Création d'un prêt", "loan", loan_id, f"Membre {member_id}; montant {money(principal)}")
    return loan_id


def update_loan(loan_id, member_id, loan_date, principal, rate, duration, first_due_date, note):
    loan_id = safe_int_id(loan_id); member_id = safe_int_id(member_id)
    principal = float(principal); rate = float(rate); duration = int(duration)
    if loan_id is None or member_id is None:
        raise ValueError("Prêt ou membre invalide.")
    if principal <= 0 or rate < 0 or duration < 1 or duration > 60:
        raise ValueError("Valeurs du prêt invalides.")
    lt = 'public.loans' if use_supabase() else 'loans'
    it = 'public.loan_installments' if use_supabase() else 'loan_installments'
    total_due = principal * (1 + rate / 100.0)
    with db() as con:
        loan = con.execute(f"SELECT id FROM {lt} WHERE id=?", (loan_id,)).fetchone()
        if not loan:
            raise ValueError("Prêt introuvable.")
        paid_row = con.execute(f"SELECT COALESCE(SUM(amount_paid),0) AS paid, COUNT(*) AS n FROM {it} WHERE loan_id=? AND COALESCE(amount_paid,0)>0", (loan_id,)).fetchone()
        paid_total = float(paid_row['paid'] or 0)
        paid_count = int(paid_row['n'] or 0)
        old_count_row = con.execute(f"SELECT COUNT(*) AS n FROM {it} WHERE loan_id=?", (loan_id,)).fetchone()
        old_count = int(old_count_row['n'] or 0)
        if paid_count and duration != old_count:
            raise ValueError("Le nombre d'échéances ne peut pas être modifié après le début des remboursements. Modifiez les échéances une par une.")
        if total_due + 0.01 < paid_total:
            raise ValueError("Le nouveau total dû ne peut pas être inférieur aux remboursements déjà enregistrés.")
        con.execute(f"UPDATE {lt} SET member_id=?, loan_date=?, principal=?, interest_rate=?, total_due=?, duration_months=?, first_due_date=?, note=?, total_interest_rate=?, installments_count=? WHERE id=?",
                    (member_id, loan_date.isoformat(), principal, rate, total_due, duration, first_due_date.isoformat(), str(note or '').strip(), rate, duration, loan_id))
        rows = con.execute(f"SELECT id, installment_number, amount_paid FROM {it} WHERE loan_id=? ORDER BY installment_number", (loan_id,)).fetchall()
        # Si aucun remboursement n'a commencé, la modification du nombre ou du début
        # du calendrier reconstruit proprement les échéances.
        if paid_count == 0:
            con.execute(f"DELETE FROM {it} WHERE loan_id=?", (loan_id,))
            installment = total_due / duration
            for i in range(duration):
                due_date = add_months(first_due_date, i)
                amt = total_due - installment * (duration - 1) if i == duration - 1 else installment
                con.execute(f"INSERT INTO {it}(loan_id, installment_number, due_date, amount_due, amount_paid) VALUES (?,?,?,?,0)",
                            (loan_id, i + 1, due_date.isoformat(), round(amt,2)))
        else:
            # Après le début des remboursements, les lignes déjà payées restent intactes.
            unpaid = [r for r in rows if float(r['amount_paid'] or 0) <= 0.01]
            remaining = max(total_due - paid_total, 0)
            if unpaid:
                each = remaining / len(unpaid)
                for idx, r in enumerate(unpaid):
                    amt = remaining - each * (len(unpaid)-1) if idx == len(unpaid)-1 else each
                    con.execute(f"UPDATE {it} SET amount_due=? WHERE id=?", (round(amt,2), r['id']))
        con.commit()
    refresh_application_data()
    audit_log("Modification d'un prêt", "loan", loan_id, f"Membre {member_id}; montant {money(principal)}")


def delete_loan(loan_id):
    """Supprime un prêt, ses échéances et ses votes."""
    loan_id = safe_int_id(loan_id)
    if loan_id is None:
        raise ValueError("Prêt invalide.")
    lt = _table("loans")
    it = _table("loan_installments")
    vt = _table("loan_votes")
    with db() as con:
        row = con.execute(f"SELECT id FROM {lt} WHERE id=? LIMIT 1", (loan_id,)).fetchone()
        if not row:
            raise ValueError("Prêt introuvable.")
        con.execute(f"DELETE FROM {vt} WHERE loan_id=?", (loan_id,))
        con.execute(f"DELETE FROM {it} WHERE loan_id=?", (loan_id,))
        con.execute(f"DELETE FROM {lt} WHERE id=?", (loan_id,))
        con.commit()
    refresh_application_data()
    audit_log("Suppression d'un prêt", "loan", loan_id, "Prêt, échéances et votes supprimés")


def update_installment(installment_id, due_date, amount_due, amount_paid, payment_date, note):
    installment_id = safe_int_id(installment_id)
    if installment_id is None:
        raise ValueError("Échéance invalide.")
    amount_due = float(amount_due); amount_paid = float(amount_paid)
    if amount_due <= 0 or amount_paid < 0:
        raise ValueError("Les montants de l'échéance sont invalides.")
    if amount_paid > amount_due + 0.01:
        raise ValueError("Le montant remboursé ne peut pas dépasser le montant de l'échéance.")
    it = 'public.loan_installments' if use_supabase() else 'loan_installments'
    lt = 'public.loans' if use_supabase() else 'loans'
    with db() as con:
        row = con.execute(f"SELECT loan_id FROM {it} WHERE id=?", (installment_id,)).fetchone()
        if not row:
            raise ValueError("Échéance introuvable.")
        loan_id = row['loan_id']
        con.execute(f"UPDATE {it} SET due_date=?, amount_due=?, amount_paid=?, payment_date=?, note=? WHERE id=?",
                     (due_date.isoformat(), amount_due, amount_paid, payment_date.isoformat() if payment_date else None, str(note or '').strip(), installment_id))
        total = con.execute(f"SELECT COALESCE(SUM(amount_due),0) AS due, COALESCE(SUM(amount_paid),0) AS paid FROM {it} WHERE loan_id=?", (loan_id,)).fetchone()
        status = "Remboursé" if float(total['paid'] or 0) >= float(total['due'] or 0)-0.01 else "Actif"
        con.execute(f"UPDATE {lt} SET status=? WHERE id=?", (status, loan_id))
        con.commit()
    refresh_application_data()
    audit_log("Modification d'une échéance", "loan_installment", installment_id, f"Montant prévu: {money(amount_due)}; payé: {money(amount_paid)}")

def delete_installment(installment_id):
    """Supprime une échéance et recalcule le statut du prêt."""
    installment_id = safe_int_id(installment_id)
    if installment_id is None:
        raise ValueError("Échéance invalide.")
    it = _table("loan_installments")
    lt = _table("loans")
    with db() as con:
        row = con.execute(f"SELECT loan_id FROM {it} WHERE id=? LIMIT 1", (installment_id,)).fetchone()
        if not row:
            raise ValueError("Échéance introuvable.")
        loan_id = safe_int_id(row["loan_id"])
        con.execute(f"DELETE FROM {it} WHERE id=?", (installment_id,))
        if loan_id is not None:
            total = con.execute(
                f"SELECT COUNT(*) AS n, COALESCE(SUM(amount_due),0) AS due, COALESCE(SUM(amount_paid),0) AS paid FROM {it} WHERE loan_id=?",
                (loan_id,),
            ).fetchone()
            n = int(total["n"] or 0)
            due = float(total["due"] or 0)
            paid = float(total["paid"] or 0)
            if n == 0:
                status = "Actif"
            elif paid >= due - 0.01:
                status = "Remboursé"
            else:
                status = "Actif"
            con.execute(f"UPDATE {lt} SET status=? WHERE id=?", (status, loan_id))
        con.commit()
    refresh_application_data()
    audit_log("Suppression d'une échéance", "loan_installment", installment_id, "Échéance supprimée")


def loans(member_id=None, confirmed_only=False):
    lt = 'public.loans' if use_supabase() else 'loans'
    mt = 'public.members' if use_supabase() else 'members'
    query = f"SELECT l.id,l.member_id,m.full_name,l.loan_date,l.principal,l.interest_rate,l.total_due,l.duration_months,l.first_due_date,l.status,l.note FROM {lt} l LEFT JOIN {mt} m ON m.id=l.member_id"
    clauses, params = [], []
    if member_id is not None:
        clauses.append('l.member_id=?')
        params.append(int(member_id))
    if confirmed_only:
        clauses.append("l.status IN ('Confirmé','Actif','Remboursé')")
    if clauses:
        query += ' WHERE ' + ' AND '.join(clauses)
    query += ' ORDER BY l.loan_date DESC,l.id DESC'
    return read_sql(query, params)


def get_installments(loan_id):
    it = 'public.loan_installments' if use_supabase() else 'loan_installments'
    return read_sql(f"SELECT id,loan_id,installment_number,due_date,amount_due,amount_paid,payment_date,note FROM {it} WHERE loan_id=? ORDER BY due_date,id", [int(loan_id)])


def register_installment_payment(
    installment_id,
    amount_paid,
    payment_date,
    note
):

    with db() as con:

        it = 'public.loan_installments' if use_supabase() else 'loan_installments'
        lt = 'public.loans' if use_supabase() else 'loans'
        row = con.execute(
            f"SELECT loan_id FROM {it} WHERE id=?",
            (installment_id,)
        ).fetchone()

        if not row:
            raise ValueError(
                "Échéance introuvable."
            )

        loan_id = row["loan_id"]

        current = con.execute(f"SELECT amount_due FROM {it} WHERE id=?", (installment_id,)).fetchone()
        if not current:
            raise ValueError("Échéance introuvable.")
        if float(amount_paid) < 0 or float(amount_paid) > float(current['amount_due'] or 0) + 0.01:
            raise ValueError("Le montant remboursé doit être compris entre 0 et le montant de l'échéance.")

        con.execute(
            f"UPDATE {it} SET amount_paid=?, payment_date=?, note=? WHERE id=?",
            (
                float(amount_paid),
                payment_date.isoformat(),
                note.strip(),
                installment_id,
            )
        )

        total = con.execute(
            f"SELECT SUM(amount_due) AS due, SUM(amount_paid) AS paid FROM {it} WHERE loan_id=?",
            (loan_id,)
        ).fetchone()

        due = float(total["due"] or 0)
        paid = float(total["paid"] or 0)

        status = (
            "Remboursé"
            if paid >= due - 0.01
            else "Actif"
        )

        con.execute(
            f"UPDATE {lt} SET status=? WHERE id=?",
            (
                status,
                loan_id,
            )
        )

        con.commit()
    refresh_application_data()
    audit_log("Enregistrement d'un remboursement", "loan_installment", installment_id, f"Montant payé: {money(amount_paid)}; statut prêt: {status}")



# ============================================================
# COMMUNICATION MEMBRES / VALIDATION DES PRÊTS
# ============================================================

def _table(name):
    return f"public.{name}" if use_supabase() else name


def create_member_message(member_id, message, subject="", message_type="message",
                          sender_role="member", sender_member_id=None,
                          attachment_name=None, attachment_mime=None, attachment_data=None):
    """Crée un message avec pièce jointe facultative (image/PDF/Word)."""
    member_id = safe_int_id(member_id)
    if member_id is None or not str(message or "").strip():
        raise ValueError("Le membre et le message sont obligatoires.")
    if attachment_data is not None:
        if not isinstance(attachment_data, (bytes, bytearray, memoryview)):
            raise ValueError("La pièce jointe est invalide.")
        if len(attachment_data) > 10 * 1024 * 1024:
            raise ValueError("La pièce jointe ne doit pas dépasser 10 Mo.")
    table = _table("member_messages")
    with db() as con:
        con.execute(
            f"""INSERT INTO {table}
                (member_id, sender_role, sender_member_id, subject, message, message_type,
                 is_read, attachment_name, attachment_mime, attachment_data)
                VALUES (?, ?, ?, ?, ?, ?, FALSE, ?, ?, ?)""",
            (member_id, sender_role, safe_int_id(sender_member_id),
             str(subject or "").strip(), str(message).strip(), message_type,
             str(attachment_name or "").strip() or None,
             str(attachment_mime or "").strip() or None,
             bytes(attachment_data) if attachment_data is not None else None),
        )
        con.commit()
    audit_log("Message envoyé à un membre" if sender_role == "admin" else "Message membre envoyé", "message", member_id, f"Type: {message_type}; Objet: {subject or 'Sans objet'}")


def get_member_messages(member_id=None, unread_only=False):
    table = _table("member_messages")
    mt = _table("members")
    query = f"""
        SELECT mm.id, mm.member_id, m.full_name AS member_name,
               mm.sender_role, mm.sender_member_id, mm.subject, mm.message,
               mm.message_type, mm.is_read, mm.attachment_name, mm.attachment_mime,
               mm.attachment_data, mm.created_at
        FROM {table} mm
        LEFT JOIN {mt} m ON m.id=mm.sender_member_id
    """
    clauses, params = [], []
    if member_id is not None:
        clauses.append("mm.member_id=?")
        params.append(int(member_id))
    if unread_only:
        clauses.append("COALESCE(mm.is_read,FALSE)=FALSE")
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY mm.created_at DESC, mm.id DESC"
    return read_sql(query, params)


def mark_message_read(message_id):
    table = _table("member_messages")
    with db() as con:
        con.execute(f"UPDATE {table} SET is_read=TRUE WHERE id=?", (safe_int_id(message_id),))
        con.commit()


def create_member_reminder(member_id, reminder_type, title, message, due_date=None,
                           whatsapp_sent=False):
    member_id = safe_int_id(member_id)
    if member_id is None or not str(message or "").strip():
        raise ValueError("Le membre et le rappel sont obligatoires.")
    table = _table("member_reminders")
    with db() as con:
        con.execute(
            f"""INSERT INTO {table}
                (member_id, reminder_type, title, message, due_date, whatsapp_sent)
                VALUES (?, ?, ?, ?, ?, ?)""",
            (member_id, str(reminder_type), str(title), str(message).strip(),
             due_date.isoformat() if due_date else None, bool(whatsapp_sent)),
        )
        con.commit()
    audit_log("Rappel créé", "reminder", member_id, f"Type: {reminder_type}; titre: {title}")


def get_member_reminders(member_id):
    table = _table("member_reminders")
    return read_sql(
        f"""SELECT id, member_id, reminder_type, title, message, due_date,
                   whatsapp_sent, created_at
            FROM {table}
            WHERE member_id=?
            ORDER BY created_at DESC, id DESC""",
        [int(member_id)],
    )


def send_member_message_to_admin(member_id, subject, message, message_type="message",
                                 attachment_name=None, attachment_mime=None, attachment_data=None):
    """Le membre écrit à l'administration avec pièce jointe facultative."""
    create_member_message(
        member_id, message, subject, message_type,
        sender_role="member", sender_member_id=member_id,
        attachment_name=attachment_name, attachment_mime=attachment_mime, attachment_data=attachment_data,
    )
    try:
        member_row = read_sql(f"SELECT full_name, phone FROM {_table('members')} WHERE id=? LIMIT 1", [member_id])
        member_name = str(member_row.iloc[0]["full_name"]) if not member_row.empty else f"Membre #{member_id}"
        member_phone = str(member_row.iloc[0]["phone"] or "") if not member_row.empty else ""
    except Exception:
        member_name = f"Membre #{member_id}"
        member_phone = ""
    notify_admin_whatsapp(
        "Nouveau message d'un membre",
        f"Membre : {member_name}\nTéléphone : {member_phone or 'non renseigné'}\nType : {message_type}\nObjet : {str(subject or '').strip() or 'Sans objet'}\nMessage :\n{str(message).strip()}\n\nConnectez-vous à l'application pour répondre.",
    )


def send_admin_message_to_member(member_id, subject, message, message_type="message",
                                 attachment_name=None, attachment_mime=None, attachment_data=None):
    """L'administration répond ou informe un membre avec pièce jointe facultative."""
    create_member_message(
        member_id, message, subject, message_type,
        sender_role="admin", sender_member_id=None,
        attachment_name=attachment_name, attachment_mime=attachment_mime, attachment_data=attachment_data,
    )


def ensure_loan_votes(loan_id):
    """Crée les bulletins uniquement pour une demande réellement soumise aux votes."""
    loan_id = safe_int_id(loan_id)
    if loan_id is None:
        return
    lt, mt, vt = _table("loans"), _table("members"), _table("loan_votes")
    with db() as con:
        loan = con.execute(f"SELECT member_id FROM {lt} WHERE id=?", (loan_id,)).fetchone()
        if not loan:
            return
        borrower_id = safe_int_id(loan["member_id"])
        if borrower_id is None:
            return
        # Une seule requête d'insertion en masse au lieu d'une requête par membre.
        if use_supabase():
            con.execute(
                f"""INSERT INTO {vt}(loan_id, voter_member_id, decision)
                    SELECT ?, m.id, 'En attente'
                    FROM {mt} m
                    WHERE m.active IS TRUE AND m.id<>?
                    ON CONFLICT (loan_id, voter_member_id) DO NOTHING""",
                (loan_id, borrower_id),
            )
        else:
            con.execute(
                f"""INSERT OR IGNORE INTO {vt}(loan_id, voter_member_id, decision)
                    SELECT ?, m.id, 'En attente'
                    FROM {mt} m
                    WHERE COALESCE(m.active,1)=1 AND m.id<>?""",
                (loan_id, borrower_id),
            )
        con.commit()



def loan_vote_status(loan_id):
    """Lit uniquement les votes existants et calcule leur résultat.

    Aucun bulletin n'est créé ici : cela évite toute requête/écriture implicite
    lors de l'affichage d'un prêt. Une approbation administrative classique
    (mode ``votes``) ne contourne jamais la seconde validation des membres.
    """
    loan_id = safe_int_id(loan_id)
    if loan_id is None:
        return pd.DataFrame(), "En attente de validation"
    vt, mt, lt = _table("loan_votes"), _table("members"), _table("loans")
    with db() as con:
        loan = con.execute(
            f"SELECT COALESCE(admin_approved,FALSE) AS admin_approved, admin_approval_mode FROM {lt} WHERE id=?",
            (loan_id,),
        ).fetchone()
        rows = con.execute(
            f"""SELECT lv.id, lv.loan_id, lv.voter_member_id, m.full_name AS voter_name,
                       lv.decision, lv.comment, lv.created_at
                FROM {vt} lv
                LEFT JOIN {mt} m ON m.id=lv.voter_member_id
                WHERE lv.loan_id=?
                ORDER BY m.full_name, lv.id""",
            (loan_id,),
        ).fetchall()

    df = pd.DataFrame([dict(r) for r in rows]) if rows else pd.DataFrame(
        columns=["id","loan_id","voter_member_id","voter_name","decision","comment","created_at"]
    )
    if loan and bool(loan["admin_approved"]) and str(loan["admin_approval_mode"] or "") == "exceptionnelle":
        return df, "Confirmé par l'administration"

    total = len(df)
    vetoes = int((df["decision"].astype(str).str.strip() == "Veto").sum()) if not df.empty else 0
    approvals = int((df["decision"].astype(str).str.strip() == "Approuvé").sum()) if not df.empty else 0
    pending = int((df["decision"].astype(str).str.strip() == "En attente").sum()) if not df.empty else 0
    if vetoes:
        status = "Bloqué par un veto"
    elif total > 0 and approvals == total and pending == 0:
        status = "Confirmé"
    else:
        status = "En attente de validation"
    return df, status



def cast_loan_vote(loan_id, voter_member_id, decision, comment=""):
    loan_id = safe_int_id(loan_id)
    voter_member_id = safe_int_id(voter_member_id)
    decision = str(decision or "").strip()
    if decision not in {"Approuvé", "Veto"}:
        raise ValueError("Décision invalide.")
    if loan_id is None or voter_member_id is None:
        raise ValueError("Prêt ou membre invalide.")
    lt, mt, vt = _table("loans"), _table("members"), _table("loan_votes")
    with db() as con:
        loan = con.execute(
            f"SELECT member_id, status, admin_approved, admin_approval_mode FROM {lt} WHERE id=?",
            (loan_id,),
        ).fetchone()
        if not loan:
            raise ValueError("Prêt introuvable.")
        if str(loan["status"] or "") not in {"En attente de validation", "Bloqué par un veto"} or str(loan["admin_approval_mode"] or "") != "votes":
            raise ValueError("Ce prêt n'est pas actuellement soumis aux votes des membres.")
        if safe_int_id(loan["member_id"]) == voter_member_id:
            raise ValueError("Le bénéficiaire du prêt ne peut pas voter sur son propre prêt.")
        voter = con.execute(
            f"SELECT id FROM {mt} WHERE id=? AND active=TRUE", (voter_member_id,)
        ).fetchone()
        if not voter:
            raise ValueError("Membre votant introuvable ou inactif.")
        if use_supabase():
            con.execute(
                f"""INSERT INTO {vt}(loan_id, voter_member_id, decision, comment)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT (loan_id, voter_member_id)
                    DO UPDATE SET decision=EXCLUDED.decision, comment=EXCLUDED.comment,
                                  created_at=NOW()""",
                (loan_id, voter_member_id, decision, str(comment or "").strip()),
            )
        else:
            con.execute(
                f"""INSERT OR REPLACE INTO {vt}
                    (loan_id, voter_member_id, decision, comment, created_at)
                    VALUES (?, ?, ?, ?, datetime('now'))""",
                (loan_id, voter_member_id, decision, str(comment or "").strip()),
            )
        con.commit()
    _, status = loan_vote_status(loan_id)
    # Une approbation administrative reste enregistrée comme statut financier
    # « Confirmé » afin que les rapports, échéances et bulletins la comptent correctement.
    status_db = "Confirmé" if status == "Confirmé par l'administration" else status
    with db() as con:
        con.execute(f"UPDATE {lt} SET status=? WHERE id=?", (status_db, loan_id))
        con.commit()
    refresh_application_data()
    audit_log("Vote sur un emprunt", "loan", loan_id, f"Vote={decision}; statut final={status}")
    return status


def admin_approve_loan(loan_id, reason=""):
    """Confirme exceptionnellement un prêt par décision administrative.

    Cette action ne supprime pas les votes et ne modifie pas les décisions des membres.
    Elle crée simplement une autorisation administrative persistante qui prime sur le
    résultat du vote pour les calculs financiers, les remboursements et les bulletins.
    """
    loan_id = safe_int_id(loan_id)
    reason = str(reason or "").strip()
    if loan_id is None:
        raise ValueError("Prêt invalide.")
    if not reason:
        raise ValueError("Indiquez le motif de l'approbation administrative exceptionnelle.")

    lt = _table("loans")
    with db() as con:
        loan = con.execute(f"SELECT id FROM {lt} WHERE id=?", (loan_id,)).fetchone()
        if not loan:
            raise ValueError("Prêt introuvable.")
        if use_supabase():
            con.execute(
                f"""UPDATE {lt}
                    SET admin_approved=TRUE,
                        admin_approval_reason=?,
                        admin_approved_at=NOW(),
                        admin_approval_mode='exceptionnelle',
                        status='Confirmé'
                    WHERE id=?""",
                (reason, loan_id),
            )
        else:
            con.execute(
                f"""UPDATE {lt}
                    SET admin_approved=1,
                        admin_approval_reason=?,
                        admin_approved_at=datetime('now'),
                        admin_approval_mode='exceptionnelle',
                        status='Confirmé'
                    WHERE id=?""",
                (reason, loan_id),
            )
        con.commit()
    refresh_application_data()
    audit_log("Approbation exceptionnelle d'un prêt", "loan", loan_id, "Prêt confirmé sans vote")
    return "Confirmé par l'administration"


def revoke_admin_loan_approval(loan_id):
    """Retire une approbation administrative et réévalue immédiatement les votes."""
    loan_id = safe_int_id(loan_id)
    if loan_id is None:
        raise ValueError("Prêt invalide.")
    lt = _table("loans")
    with db() as con:
        loan = con.execute(f"SELECT id FROM {lt} WHERE id=?", (loan_id,)).fetchone()
        if not loan:
            raise ValueError("Prêt introuvable.")
        con.execute(
            f"UPDATE {lt} SET admin_approved=FALSE, admin_approval_reason=NULL, admin_approved_at=NULL, admin_approval_mode=NULL WHERE id=?",
            (loan_id,),
        )
        con.commit()
    _, status = loan_vote_status(loan_id)
    with db() as con:
        con.execute(f"UPDATE {lt} SET status=? WHERE id=?", (status, loan_id))
        con.commit()
    refresh_application_data()
    audit_log("Retrait d'une approbation administrative", "loan", loan_id, f"Statut réévalué: {status}")
    return status


def loan_vote_summaries():
    """Retourne les synthèses de vote en une seule requête.

    Les prêts Confirmé/Actif/Remboursé ne sont volontairement pas interrogés.
    """
    lt, mt, vt = _table("loans"), _table("members"), _table("loan_votes")
    return read_sql(
        f"""SELECT l.id AS loan_id, l.member_id, m.full_name, l.principal, l.status,
                   COUNT(lv.id) AS total_votes,
                   COALESCE(SUM(CASE WHEN lv.decision='Approuvé' THEN 1 ELSE 0 END),0) AS approvals,
                   COALESCE(SUM(CASE WHEN lv.decision='Veto' THEN 1 ELSE 0 END),0) AS vetoes,
                   COALESCE(SUM(CASE WHEN lv.decision='En attente' THEN 1 ELSE 0 END),0) AS pending
            FROM {lt} l
            LEFT JOIN {mt} m ON m.id=l.member_id
            LEFT JOIN {vt} lv ON lv.loan_id=l.id
            WHERE l.status IN ('En attente de validation','Bloqué par un veto')
            GROUP BY l.id, l.member_id, m.full_name, l.principal, l.status
            ORDER BY l.loan_date DESC, l.id DESC"""
    )


def loan_votes_for_member(member_id):
    lt, vt, mt = _table("loans"), _table("loan_votes"), _table("members")
    return read_sql(
        f"""SELECT l.id AS loan_id, l.member_id AS borrower_id,
                   borrower.full_name AS borrower_name, l.loan_date, l.principal,
                   l.status, lv.decision, lv.comment, lv.created_at
            FROM {lt} l
            JOIN {vt} lv ON lv.loan_id=l.id
            JOIN {mt} borrower ON borrower.id=l.member_id
            WHERE lv.voter_member_id=? AND l.member_id<>?
            ORDER BY l.loan_date DESC, l.id DESC""",
        [int(member_id), int(member_id)],
    )


# ============================================================
# DATES / RAPPELS
# ============================================================

def _format_reminder_date(value):
    """Formate une date venant de PostgreSQL, SQLite, Pandas ou datetime."""
    if value is None or pd.isna(value):
        return "Date non définie"
    if isinstance(value, datetime):
        return value.strftime("%d/%m/%Y")
    if isinstance(value, date):
        return value.strftime("%d/%m/%Y")
    try:
        ts = pd.to_datetime(value, errors="coerce")
        if pd.notna(ts):
            return ts.strftime("%d/%m/%Y")
    except Exception:
        pass
    return str(value)

def installment_status(due_date, amount_due, amount_paid):
    """Statut lisible d'une échéance."""
    due = float(amount_due or 0)
    paid = float(amount_paid or 0)
    if paid >= due - 0.01:
        return "Payée"
    if paid > 0:
        return "Partiellement payée"
    try:
        due_d = pd.to_datetime(due_date).date()
        if due_d < date.today():
            return "En retard"
    except Exception:
        pass
    return "À venir"

# ============================================================
# WHATSAPP
# ============================================================

def contribution_message(member_name, d=None):

    d = d or date.today()

    return (
        f"Bonjour {member_name},\n\n"
        f"Petit rappel concernant votre cotisation "
        f"du mois de {month_label(d)}.\n"
        f"Merci d'effectuer votre versement "
        f"dès que possible.\n\n"
        f"Cordialement,\n"
        f"{ADMIN_NAME}\n"
        f"Épargne Étudiant"
    )


def contribution_receipt_message(member_name, amount, payment_date, month):
    """Confirme clairement la réception d'une cotisation déjà enregistrée."""
    return (
        f"Bonjour {member_name},\n\n"
        f"Nous vous confirmons la bonne réception de votre cotisation.\n"
        f"Montant reçu : {money(amount)}\n"
        f"Date de réception : {_format_reminder_date(payment_date)}\n"
        f"Mois concerné : {month or 'non précisé'}\n\n"
        f"Merci pour votre versement et votre participation à Épargne Étudiant.\n\n"
        f"Cordialement,\n{ADMIN_NAME}\nÉpargne Étudiant"
    )


def loan_message(
    member_name,
    amount,
    due_date
):

    return (
        f"Bonjour {member_name},\n\n"
        f"Rappel concernant votre échéance de prêt "
        f"de {money(amount)}, prévue le "
        f"{due_date.strftime('%d/%m/%Y')}.\n\n"
        f"Merci d'effectuer votre remboursement "
        f"dans les délais.\n\n"
        f"Cordialement,\n"
        f"{ADMIN_NAME}\n"
        f"Épargne Étudiant"
    )


def whatsapp_link(phone, message):

    phone = normalize_phone(phone)

    return (
        "https://wa.me/"
        + phone
        + "?text="
        + urllib.parse.quote(message)
    )


def send_whatsapp(phone, message):
    """Prépare un message WhatsApp sans Twilio.

    WhatsApp ne permet pas à une application Streamlit de cliquer/envoyer
    directement un message personnel sans passer par une API WhatsApp.
    On ouvre donc WhatsApp avec le numéro et le message déjà remplis;
    l'utilisateur n'a plus qu'à appuyer sur Envoyer dans WhatsApp.
    """
    url = whatsapp_link(phone, message)
    return {"url": url, "phone": normalize_phone(phone), "message": message}


def send_monthly_reminders():

    df = get_members(True)

    results = []

    for _, row in df.iterrows():

        message = contribution_message(
            row["full_name"]
        )

        try:

            sent = send_whatsapp(
                row["phone"],
                message
            )

            results.append({
                "Membre": row["full_name"],
                "Téléphone": row["phone"],
                "Statut": "Lien WhatsApp prêt",
                "WhatsApp": sent["url"],
            })

        except Exception as exc:

            results.append({
                "Membre": row["full_name"],
                "Téléphone": row["phone"],
                "Statut": f"Erreur : {exc}",
                "SID": "",
            })

    return pd.DataFrame(results)


# ============================================================
# ADMINISTRATEURS
# ============================================================

def get_admins():
    table = 'public.admins' if use_supabase() else 'admins'
    return read_sql(f"SELECT id,username,full_name,active,created_at FROM {table} ORDER BY full_name")


def add_admin(username, password, full_name):

    with db() as con:
        con.execute(
            """
            INSERT INTO admins(
                username,
                password,
                full_name
            )
            VALUES (?, ?, ?)
            """,
            (
                username.strip(),
                password,
                full_name.strip(),
            )
        )
        con.commit()
    audit_log("Création d'un administrateur", "admin", None, f"Nom: {full_name.strip()}; identifiant: {username.strip()}")


# ============================================================
# TABLEAU DE BORD
# ============================================================

def dashboard():

    mdf = get_members(True)
    cdf = contributions()
    ldf = loans(confirmed_only=True)

    total_saved = (
        float(cdf["amount"].sum())
        if not cdf.empty
        else 0
    )

    total_borrowed = (
        float(ldf["principal"].sum())
        if not ldf.empty
        else 0
    )

    total_due = (
        float(ldf["total_due"].sum())
        if not ldf.empty
        else 0
    )

    brand_hero(
        "Construire son avenir, un versement à la fois",
        "Suivez les cotisations, les prêts et les projets des étudiants en toute simplicité."
    )

    col1, col2, col3, col4 = st.columns(4)

    with col1:
        st.metric("Membres actifs", len(mdf))
    with col2:
        st.metric("Total épargné", money(total_saved))
    with col3:
        st.metric("Total emprunté", money(total_borrowed))
    with col4:
        st.metric("Total à rembourser", money(total_due))

    # Alertes prioritaires : échéances proches (7 jours) et deux mois sans cotisation.
    st.markdown('<div class="section-title">🚨 Alertes prioritaires</div>', unsafe_allow_html=True)
    alerts = []
    try:
        upcoming = all_installments(confirmed_only=True)
        if not upcoming.empty:
            upcoming = upcoming.copy()
            upcoming["due_date_dt"] = pd.to_datetime(upcoming["due_date"], errors="coerce").dt.date
            upcoming["amount_due_num"] = pd.to_numeric(upcoming["amount_due"], errors="coerce").fillna(0)
            upcoming["amount_paid_num"] = pd.to_numeric(upcoming["amount_paid"], errors="coerce").fillna(0)
            upcoming["reste"] = (upcoming["amount_due_num"] - upcoming["amount_paid_num"]).clip(lower=0)
            limit_date = date.today() + timedelta(days=7)
            near = upcoming[(upcoming["reste"] > 0.01) & upcoming["due_date_dt"].notna() & (upcoming["due_date_dt"] >= date.today()) & (upcoming["due_date_dt"] <= limit_date)]
            for _, item in near.iterrows():
                alerts.append({"Priorité": "🔴 Échéance proche", "Membre": item.get("full_name", "—"), "Détail": f"Échéance du {item['due_date_dt'].strftime('%d/%m/%Y')} — reste {money(item['reste'])}", "Date de tri": item["due_date_dt"]})
    except Exception:
        pass

    # Deux mois calendaires consécutifs sans versement (cotisation mensuelle).
    first_month = date.today().replace(day=1)
    previous_month = add_months(first_month, -1)
    two_months_before = add_months(first_month, -2)
    if not cdf.empty:
        contrib_dates = cdf.copy()
        contrib_dates["payment_date_dt"] = pd.to_datetime(contrib_dates.get("payment_date"), errors="coerce")
    else:
        contrib_dates = pd.DataFrame(columns=["member_id", "payment_date_dt"])
    for _, member in mdf.iterrows():
        mid = safe_int_id(member.get("id"))
        if mid is None:
            continue
        member_payments = contrib_dates[contrib_dates["member_id"] == mid] if not contrib_dates.empty else contrib_dates
        month_keys = set(member_payments["payment_date_dt"].dropna().dt.strftime("%Y-%m").tolist()) if not member_payments.empty else set()
        prev_key = previous_month.strftime("%Y-%m")
        prev2_key = two_months_before.strftime("%Y-%m")
        if prev_key not in month_keys and prev2_key not in month_keys:
            alerts.append({"Priorité": "🟠 2 mois sans cotisation", "Membre": member.get("full_name", "—"), "Détail": f"Aucun versement en {month_label(previous_month)} et {month_label(two_months_before)}", "Date de tri": previous_month})

    if alerts:
        alert_df = pd.DataFrame(alerts).sort_values("Date de tri", ascending=True).drop(columns=["Date de tri"])
        st.dataframe(alert_df, use_container_width=True, hide_index=True)
    else:
        st.success("Aucune échéance à moins de 7 jours et aucun membre sans cotisation pendant deux mois consécutifs.")

    st.markdown('<div class="section-title">📊 Résumé des membres</div>', unsafe_allow_html=True)

    rows = []

    for _, member in mdf.iterrows():

        member_id = safe_int_id(member.get("id"))
        if member_id is None:
            continue

        saved = cdf[
            cdf["member_id"] == member_id
        ]["amount"].sum()

        borrowed = ldf[
            ldf["member_id"] == member_id
        ]["principal"].sum()

        rows.append({
            "Membre": member["full_name"],
            "Téléphone": member["phone"],
            "Épargne": money(saved),
            "Emprunts": money(borrowed),
        })

    if rows:
        st.dataframe(
            pd.DataFrame(rows),
            use_container_width=True,
            hide_index=True
        )


# ============================================================
# PDF MEMBRE
# ============================================================

def generate_member_pdf(member_id):
    """Génère un bulletin PDF inspiré du visuel Épargne Étudiant."""
    mdf = get_members(False)
    member_rows = mdf[mdf["id"] == member_id]

    if member_rows.empty:
        raise ValueError("Membre introuvable.")

    member = member_rows.iloc[0]
    cdf = contributions(member_id)
    # Le bulletin retrace toutes les opérations liées aux prêts du membre,
    # y compris les demandes encore en attente ou refusées.
    ldf = loans(member_id)
    idf = pd.DataFrame()
    try:
        loan_ids = [safe_int_id(v) for v in ldf.get("id", pd.Series(dtype=object)).tolist()] if not ldf.empty else []
        frames = [get_installments(lid) for lid in loan_ids if lid is not None]
        if frames:
            idf = pd.concat(frames, ignore_index=True)
    except Exception:
        idf = pd.DataFrame()

    # Les colonnes peuvent être absentes ou contenir des valeurs texte/NULL.
    # On garantit les colonnes nécessaires avant tout tri/calcul : cela évite
    # notamment le KeyError sur due_date quand aucun prêt confirmé n'existe.
    required_idf_cols = ["id", "loan_id", "installment_number", "due_date", "amount_due", "amount_paid", "payment_date", "note"]
    if idf is None or not isinstance(idf, pd.DataFrame):
        idf = pd.DataFrame(columns=required_idf_cols)
    for _col in required_idf_cols:
        if _col not in idf.columns:
            idf[_col] = pd.Series(index=idf.index, dtype=object)
    if not idf.empty:
        idf["due_date"] = pd.to_datetime(idf["due_date"], errors="coerce")
        idf["payment_date"] = pd.to_datetime(idf["payment_date"], errors="coerce")
    amount_series = pd.to_numeric(cdf.get("amount", pd.Series(dtype=float)), errors="coerce").fillna(0)
    approved_loans = ldf[ldf.get("status", pd.Series(index=ldf.index, dtype=object)).isin(["Confirmé", "Actif", "Remboursé"])] if not ldf.empty else ldf
    principal_series = pd.to_numeric(approved_loans.get("principal", pd.Series(dtype=float)), errors="coerce").fillna(0)
    due_series = pd.to_numeric(approved_loans.get("total_due", pd.Series(dtype=float)), errors="coerce").fillna(0)
    total_saved = float(amount_series.sum())
    total_borrowed = float(principal_series.sum())
    total_due = float(due_series.sum())
    paid_series = pd.to_numeric(idf.get("amount_paid", pd.Series(dtype=float)), errors="coerce").fillna(0)
    installment_due_series = pd.to_numeric(idf.get("amount_due", pd.Series(dtype=float)), errors="coerce").fillna(0)
    total_repaid = float(paid_series.sum())
    total_installment_due = float(installment_due_series.sum())
    total_remaining = max(total_installment_due - total_repaid, 0)

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=13 * mm,
        leftMargin=13 * mm,
        topMargin=13 * mm,
        bottomMargin=14 * mm,
        title=f"Bulletin d'épargne - {member['full_name']}",
        author=ADMIN_NAME,
    )

    styles = getSampleStyleSheet()
    title_style = styles["Title"].clone("BrandTitle")
    title_style.fontName = "Helvetica-Bold"
    title_style.fontSize = 19
    title_style.leading = 22
    title_style.textColor = colors.HexColor(BRAND_NAVY)

    subtitle_style = styles["Normal"].clone("BrandSubtitle")
    subtitle_style.fontSize = 9.5
    subtitle_style.leading = 13
    subtitle_style.textColor = colors.HexColor("#53657D")

    heading_style = styles["Heading2"].clone("BrandHeading")
    heading_style.fontName = "Helvetica-Bold"
    heading_style.fontSize = 12.5
    heading_style.leading = 15
    heading_style.textColor = colors.HexColor(BRAND_NAVY)
    heading_style.spaceBefore = 5
    heading_style.spaceAfter = 5

    small_style = styles["Normal"].clone("BrandSmall")
    small_style.fontSize = 8.5
    small_style.leading = 11
    small_style.textColor = colors.HexColor("#53657D")

    story = []

    # En-tête visuel avec la photo fournie.
    header_cells = []
    if ASSET_IMAGE.exists():
        image = RLImage(str(ASSET_IMAGE), width=42 * mm, height=42 * mm)
        header_cells.append(image)
    else:
        header_cells.append(Spacer(42 * mm, 42 * mm))

    header_text = [
        Paragraph("ÉPARGNE ÉTUDIANT", title_style),
        Spacer(1, 2 * mm),
        Paragraph("Petits efforts, grands projets !", subtitle_style),
        Spacer(1, 6 * mm),
        Paragraph(f"<b>{member['full_name']}</b>", styles["Heading2"]),
        Paragraph(
            f"WhatsApp : +{normalize_phone(member['phone'])}<br/>"
            f"Administrateur : {ADMIN_NAME}",
            small_style,
        ),
    ]

    header_table = Table([[header_cells[0], header_text]], colWidths=[47 * mm, 132 * mm])
    header_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F7FBFE")),
        ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#D7E5F0")),
        ("ROUNDEDCORNERS", [8, 8, 8, 8]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.append(header_table)
    story.append(Spacer(1, 7 * mm))

    # Cartes de synthèse.
    summary_data = [[
        Paragraph("<b>ÉPARGNE</b><br/><font size=14>%s</font>" % money(total_saved), styles["Normal"]),
        Paragraph("<b>EMPRUNTÉ</b><br/><font size=14>%s</font>" % money(total_borrowed), styles["Normal"]),
        Paragraph("<b>REMBOURSÉ</b><br/><font size=14>%s</font>" % money(total_repaid), styles["Normal"]),
        Paragraph("<b>RESTE À PAYER</b><br/><font size=14>%s</font>" % money(total_remaining), styles["Normal"]),
    ]]
    summary = Table(summary_data, colWidths=[44.6 * mm] * 4)
    summary.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#EAF5FB")),
        ("BACKGROUND", (1, 0), (1, 0), colors.HexColor("#FFF0F3")),
        ("BACKGROUND", (2, 0), (2, 0), colors.HexColor("#EAF6F3")),
        ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor(BRAND_NAVY)),
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#D7E5F0")),
        ("INNERGRID", (0, 0), (-1, -1), 0.6, colors.white),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(summary)
    story.append(Spacer(1, 6 * mm))

    # Cotisations.
    story.append(Paragraph("Historique des cotisations", heading_style))
    contribution_data = [["Date", "Membre", "Mois", "Montant", "Note"]]
    for _, row in cdf.iterrows():
        contribution_data.append([
            str(row.get("payment_date", "")),
            str(member["full_name"]),
            str(row.get("month_label", "")),
            money(pd.to_numeric(row.get("amount", 0), errors="coerce") if pd.notna(row.get("amount", 0)) else 0),
            str(row.get("note", "") or ""),
        ])
    if len(contribution_data) == 1:
        contribution_data.append(["-", str(member["full_name"]), "-", "-", "Aucune cotisation enregistrée"])

    table = Table(
        contribution_data,
        repeatRows=1,
        colWidths=[25 * mm, 40 * mm, 25 * mm, 32 * mm, 57 * mm],
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(BRAND_NAVY)),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D8E0E8")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7FAFC")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(table)
    story.append(Spacer(1, 6 * mm))

    # Emprunts.
    story.append(Paragraph("Historique des emprunts et demandes", heading_style))
    loan_data = [["Date", "Principal", "Taux", "Total dû", "Durée", "Statut"]]
    for _, row in ldf.iterrows():
        loan_data.append([
            str(row["loan_date"]),
            money(row["principal"]),
            f"{row['interest_rate']} %",
            money(row["total_due"]),
            f"{row['duration_months']} mois",
            str(row["status"]),
        ])
    if len(loan_data) == 1:
        loan_data.append(["-", "-", "-", "-", "-", "Aucun emprunt enregistré"])

    loan_table = Table(
        loan_data,
        repeatRows=1,
        colWidths=[27 * mm, 31 * mm, 20 * mm, 31 * mm, 27 * mm, 43 * mm],
    )
    loan_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(BRAND_GREEN)),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.8),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D8E0E8")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7FAFC")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(loan_table)
    story.append(Spacer(1, 6 * mm))

    # Historique détaillé des échéances et remboursements du membre.
    story.append(Paragraph("Historique des remboursements et solde", heading_style))
    payment_data = [["Emprunt", "Échéance", "Date prévue", "Prévu", "Remboursé", "Reste", "Date paiement", "Statut", "Note"]]
    for _, r in (idf.sort_values(["due_date", "id"], na_position="last") if not idf.empty else idf).iterrows():
        due = float(r.get("amount_due", 0) or 0)
        paid = float(r.get("amount_paid", 0) or 0)
        payment_data.append([
            f"#{safe_int_id(r.get('loan_id')) or '—'}",
            str(r.get("installment_number", "")),
            _format_reminder_date(r.get("due_date")),
            money(due),
            money(paid),
            money(max(due-paid, 0)),
            _format_reminder_date(r.get("payment_date")) if pd.notna(r.get("payment_date")) else "—",
            installment_status(r.get("due_date"), due, paid),
            str(r.get("note") or "—"),
        ])
    if len(payment_data) == 1:
        payment_data.append(["—", "—", "—", money(0), money(0), money(0), "—", "Aucune échéance enregistrée", "—"])
    payment_table = Table(payment_data, repeatRows=1, colWidths=[13*mm, 13*mm, 22*mm, 23*mm, 23*mm, 21*mm, 23*mm, 27*mm, 18*mm])
    payment_table.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor(BRAND_NAVY)),
        ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("FONTSIZE", (0,0), (-1,-1), 7.3),
        ("GRID", (0,0), (-1,-1), 0.35, colors.HexColor("#D8E0E8")),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F7FAFC")]),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 4),
        ("RIGHTPADDING", (0,0), (-1,-1), 4),
        ("TOPPADDING", (0,0), (-1,-1), 4),
        ("BOTTOMPADDING", (0,0), (-1,-1), 4),
    ]))
    story.append(payment_table)
    story.append(Spacer(1, 7 * mm))

    story.append(
        Paragraph(
            "« Mon avenir se construit aujourd’hui. »",
            ParagraphStyle(
                "Quote",
                parent=styles["Normal"],
                fontName="Helvetica-Oblique",
                fontSize=10,
                textColor=colors.HexColor(BRAND_NAVY),
                alignment=1,
            ),
        )
    )
    story.append(Spacer(1, 2 * mm))
    story.append(
        Paragraph(
            f"Document généré le {date.today().strftime('%d/%m/%Y')} · {ADMIN_NAME} · Épargne Étudiant",
            small_style,
        )
    )
    story.append(Spacer(1, 5 * mm))
    story.append(Paragraph("Signature de l'administrateur", small_style))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph("<b>Abdou Latif Diouf</b>", ParagraphStyle("MemberSignature", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=12, textColor=colors.HexColor(BRAND_NAVY))))

    def draw_footer(canvas, doc):
        canvas.saveState()
        page_w, page_h = A4
        canvas.setFillColor(colors.HexColor(BRAND_NAVY))
        canvas.rect(0, page_h - 5 * mm, page_w, 5 * mm, stroke=0, fill=1)
        canvas.setFillColor(colors.HexColor(BRAND_PINK))
        canvas.rect(0, page_h - 6.5 * mm, page_w * 0.34, 1.5 * mm, stroke=0, fill=1)
        canvas.setStrokeColor(colors.HexColor(BRAND_BLUE))
        canvas.setLineWidth(1.1)
        canvas.line(13 * mm, 11 * mm, page_w - 13 * mm, 11 * mm)
        canvas.setFont("Helvetica-Bold", 7.5)
        canvas.setFillColor(colors.HexColor(BRAND_NAVY))
        canvas.drawString(13 * mm, 6.5 * mm, "ÉPARGNE ÉTUDIANT  •  PETITS EFFORTS, GRANDS PROJETS")
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.HexColor("#687A90"))
        canvas.drawRightString(page_w - 13 * mm, 6.5 * mm, f"Page {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    buffer.seek(0)
    return buffer.getvalue()




# ============================================================
# RAPPORT GLOBAL PDF + EXCEL
# ============================================================

def all_installments(confirmed_only=False):
    """Récupère toutes les échéances; les prêts non confirmés peuvent être exclus."""
    if use_supabase():
        tables = ('public.loan_installments', 'public.loans', 'public.members')
    else:
        tables = ('loan_installments', 'loans', 'members')
    return read_sql(f"""
        SELECT i.id, i.loan_id, i.installment_number, i.due_date,
               i.amount_due, i.amount_paid, i.payment_date, i.note,
               l.member_id, m.full_name
        FROM {tables[0]} i
        JOIN {tables[1]} l ON l.id=i.loan_id
        JOIN {tables[2]} m ON m.id=l.member_id
        {"WHERE l.status IN ('Confirmé','Actif','Remboursé')" if confirmed_only else ""}
        ORDER BY i.due_date, i.id
    """)


def global_report_data():
    """Construit une vue globale et détaillée de toute l'épargne enregistrée."""
    mdf = get_members(False).copy()
    cdf = contributions().copy()
    ldf = loans(confirmed_only=True).copy()

    if cdf.empty:
        cdf = pd.DataFrame(columns=["id", "member_id", "full_name", "payment_date", "month_label", "amount", "note"])
    if ldf.empty:
        ldf = pd.DataFrame(columns=["id", "member_id", "full_name", "loan_date", "principal", "interest_rate", "total_due", "duration_months", "first_due_date", "status", "note"])

    # Échéances et remboursements enregistrés : une seule requête.
    try:
        idf = all_installments(confirmed_only=True).copy()
    except Exception:
        idf = pd.DataFrame(columns=["id", "loan_id", "installment_number", "due_date", "amount_due", "amount_paid", "payment_date", "note", "member_id", "full_name"])

    total_contributed = float(pd.to_numeric(cdf.get("amount", pd.Series(dtype=float)), errors="coerce").fillna(0).sum())
    total_borrowed = float(pd.to_numeric(ldf.get("principal", pd.Series(dtype=float)), errors="coerce").fillna(0).sum())
    total_received = float(pd.to_numeric(idf.get("amount_paid", pd.Series(dtype=float)), errors="coerce").fillna(0).sum())
    total_due = float(pd.to_numeric(idf.get("amount_due", pd.Series(dtype=float)), errors="coerce").fillna(0).sum())
    outstanding = max(total_due - total_received, 0.0)
    available = total_contributed + total_received - total_borrowed

    if not cdf.empty:
        cdf["amount"] = pd.to_numeric(cdf["amount"], errors="coerce").fillna(0)
        cdf["payment_date"] = cdf["payment_date"].astype(str)
    if not ldf.empty:
        for col in ["principal", "interest_rate", "total_due"]:
            ldf[col] = pd.to_numeric(ldf[col], errors="coerce").fillna(0)
        ldf["loan_date"] = ldf["loan_date"].astype(str)
        ldf["first_due_date"] = ldf["first_due_date"].astype(str)
    if not idf.empty:
        for col in ["amount_due", "amount_paid"]:
            idf[col] = pd.to_numeric(idf[col], errors="coerce").fillna(0)
        idf["remaining"] = (idf["amount_due"] - idf["amount_paid"]).clip(lower=0)
        idf["due_date"] = idf["due_date"].astype(str)
        idf["payment_date"] = idf["payment_date"].fillna("").astype(str)

    rows = []
    for _, member in mdf.iterrows():
        mid = safe_int_id(member.get("id"))
        if mid is None:
            continue
        mc = cdf[cdf["member_id"] == mid] if not cdf.empty else cdf
        ml = ldf[ldf["member_id"] == mid] if not ldf.empty else ldf
        mi = idf[idf["member_id"] == mid] if not idf.empty else idf
        contributed = float(mc["amount"].sum()) if not mc.empty else 0
        borrowed = float(ml["principal"].sum()) if not ml.empty else 0
        received = float(mi["amount_paid"].sum()) if not mi.empty else 0
        due = float(mi["amount_due"].sum()) if not mi.empty else 0
        months = sorted(set(str(x) for x in mc["month_label"].dropna())) if not mc.empty else []
        rows.append({
            "Membre": member["full_name"],
            "Téléphone": member["phone"],
            "Mois de cotisation": ", ".join(months),
            "Nombre de mois": len(months),
            "Total cotisé": contributed,
            "Total emprunté": borrowed,
            "Somme reçue": received,
            "Échéances prévues": due,
            "Reste à recevoir": max(due - received, 0),
            "Disponible net": contributed + received - borrowed,
        })

    summary_df = pd.DataFrame(rows)
    return {
        "members": mdf,
        "contributions": cdf,
        "loans": ldf,
        "installments": idf,
        "summary": summary_df,
        "total_contributed": total_contributed,
        "total_borrowed": total_borrowed,
        "total_received": total_received,
        "total_due": total_due,
        "outstanding": outstanding,
        "available": available,
        "contribution_months": sorted(set(str(x) for x in cdf["month_label"].dropna())) if not cdf.empty else [],
    }


def generate_global_excel():
    """Génère un classeur Excel complet : synthèse, membres, cotisations, prêts et échéances."""
    if openpyxl is None:
        raise RuntimeError(
            "Le module openpyxl est requis pour l'export Excel. Ajoutez openpyxl dans requirements.txt puis redéployez l'application."
        )
    data = global_report_data()
    buffer = BytesIO()

    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        summary = pd.DataFrame([
            ["Total cotisé", data["total_contributed"]],
            ["Total emprunté", data["total_borrowed"]],
            ["Somme reçue sur remboursements", data["total_received"]],
            ["Total des échéances prévues", data["total_due"]],
            ["Reste à recevoir", data["outstanding"]],
            ["Somme disponible nette", data["available"]],
            ["Nombre de membres", len(data["members"])],
            ["Nombre de mois de cotisation", len(data["contribution_months"])],
            ["Mois de cotisation", ", ".join(data["contribution_months"])],
            ["Généré le", date.today().isoformat()],
        ], columns=["Indicateur", "Valeur"])
        summary.to_excel(writer, sheet_name="Synthèse", index=False)
        data["summary"].to_excel(writer, sheet_name="Par membre", index=False)
        data["contributions"].to_excel(writer, sheet_name="Cotisations", index=False)
        data["loans"].to_excel(writer, sheet_name="Emprunts", index=False)
        data["installments"].to_excel(writer, sheet_name="Échéances", index=False)

        for ws in writer.book.worksheets:
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            for col in ws.columns:
                max_len = max((len(str(cell.value)) if cell.value is not None else 0) for cell in col)
                ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 2, 12), 42)
            for cell in ws[1]:
                cell.font = cell.font.copy(bold=True)

    buffer.seek(0)
    return buffer.getvalue()


def _pdf_image(path, max_width, max_height):
    """Retourne une image PDF sans déformation, avec conservation de son ratio."""
    try:
        reader = ImageReader(str(path))
        width, height = reader.getSize()
        if not width or not height:
            return None
        ratio = min(max_width / width, max_height / height)
        img = RLImage(str(path), width=width * ratio, height=height * ratio)
        return img
    except Exception:
        return None


def generate_global_pdf():
    """Génère le rapport global PDF de toutes les opérations enregistrées."""
    data = global_report_data()
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=10 * mm,
        leftMargin=10 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        title="Rapport global - Épargne Étudiant",
        author=ADMIN_NAME,
    )

    styles = getSampleStyleSheet()
    title = styles["Title"].clone("GlobalTitle")
    title.fontName = "Helvetica-Bold"
    title.fontSize = 21
    title.leading = 24
    title.textColor = colors.HexColor(BRAND_NAVY)

    h2 = styles["Heading2"].clone("GlobalH2")
    h2.fontName = "Helvetica-Bold"
    h2.fontSize = 12.5
    h2.textColor = colors.HexColor(BRAND_NAVY)
    h2.spaceBefore = 5
    h2.spaceAfter = 5

    small = styles["Normal"].clone("GlobalSmall")
    small.fontSize = 8
    small.leading = 10
    small.textColor = colors.HexColor("#53657D")

    story = []
    header_cells = []
    img = _pdf_image(ASSET_IMAGE, 32 * mm, 25 * mm) if ASSET_IMAGE.exists() else None
    header_cells.append(img if img else Spacer(32 * mm, 20 * mm))
    header_cells.append([
        Paragraph("ÉPARGNE ÉTUDIANT", title),
        Spacer(1, 1 * mm),
        Paragraph("Rapport global de l'épargne, des cotisations, des prêts et des échéances", small),
        Paragraph(f"Édité le {date.today().strftime('%d/%m/%Y')} — Administrateur : {ADMIN_NAME}", small),
    ])
    ht = Table([header_cells], colWidths=[40 * mm, 235 * mm])
    ht.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#F7FBFE")),
        ("BOX", (0,0), (-1,-1), 0.7, colors.HexColor("#D7E5F0")),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("LEFTPADDING", (0,0), (-1,-1), 7),
        ("RIGHTPADDING", (0,0), (-1,-1), 7),
        ("TOPPADDING", (0,0), (-1,-1), 7),
        ("BOTTOMPADDING", (0,0), (-1,-1), 7),
    ]))
    story += [ht, Spacer(1, 5 * mm)]

    metrics = [
        [Paragraph(f"<b>TOTAL COTISÉ</b><br/><font size=15>{money(data['total_contributed'])}</font>", small),
         Paragraph(f"<b>TOTAL EMPRUNTÉ</b><br/><font size=15>{money(data['total_borrowed'])}</font>", small),
         Paragraph(f"<b>SOMME REÇUE</b><br/><font size=15>{money(data['total_received'])}</font>", small),
         Paragraph(f"<b>ÉCHÉANCES RESTANTES</b><br/><font size=15>{money(data['outstanding'])}</font>", small),
         Paragraph(f"<b>DISPONIBLE NET</b><br/><font size=15>{money(data['available'])}</font>", small)]
    ]
    mt = Table(metrics, colWidths=[54 * mm] * 5)
    mt.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (0,0), colors.HexColor("#EAF5FB")),
        ("BACKGROUND", (1,0), (1,0), colors.HexColor("#FFF0F3")),
        ("BACKGROUND", (2,0), (2,0), colors.HexColor("#EAF6F3")),
        ("BACKGROUND", (3,0), (3,0), colors.HexColor("#FFF7E8")),
        ("BACKGROUND", (4,0), (4,0), colors.HexColor("#EDF0FA")),
        ("BOX", (0,0), (-1,-1), 0.5, colors.HexColor("#D7E5F0")),
        ("INNERGRID", (0,0), (-1,-1), 0.5, colors.white),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("LEFTPADDING", (0,0), (-1,-1), 7),
        ("RIGHTPADDING", (0,0), (-1,-1), 7),
        ("TOPPADDING", (0,0), (-1,-1), 7),
        ("BOTTOMPADDING", (0,0), (-1,-1), 7),
    ]))
    story += [mt, Spacer(1, 4 * mm)]

    story.append(Paragraph("1. Synthèse par membre", h2))
    summary_data = [["Membre", "Mois", "Cotisé", "Emprunté", "Reçu", "Échéances", "Reste", "Disponible net"]]
    for _, r in data["summary"].iterrows():
        summary_data.append([
            str(r["Membre"]), str(r["Nombre de mois"]), money(r["Total cotisé"]), money(r["Total emprunté"]),
            money(r["Somme reçue"]), money(r["Échéances prévues"]), money(r["Reste à recevoir"]), money(r["Disponible net"])
        ])
    if len(summary_data) == 1:
        summary_data.append(["Aucun membre", "0", money(0), money(0), money(0), money(0), money(0), money(0)])
    stbl = Table(summary_data, repeatRows=1, colWidths=[57*mm, 15*mm, 27*mm, 27*mm, 27*mm, 27*mm, 27*mm, 31*mm])
    stbl.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor(BRAND_NAVY)),
        ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("FONTSIZE", (0,0), (-1,-1), 7.5),
        ("GRID", (0,0), (-1,-1), 0.3, colors.HexColor("#D8E0E8")),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F7FAFC")]),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 4),
        ("RIGHTPADDING", (0,0), (-1,-1), 4),
        ("TOPPADDING", (0,0), (-1,-1), 4),
        ("BOTTOMPADDING", (0,0), (-1,-1), 4),
    ]))
    story += [stbl, Spacer(1, 4 * mm)]

    story.append(Paragraph("2. Toutes les cotisations enregistrées", h2))
    ctable = [["Membre", "Date", "Mois", "Montant", "Note"]]
    for _, r in data["contributions"].iterrows():
        ctable.append([str(r.get("full_name", "")), str(r.get("payment_date", "")), str(r.get("month_label", "")), money(r.get("amount", 0)), str(r.get("note", "") or "")])
    if len(ctable) == 1:
        ctable.append(["Aucune", "-", "-", money(0), ""])
    ct = Table(ctable, repeatRows=1, colWidths=[55*mm, 28*mm, 28*mm, 32*mm, 98*mm])
    ct.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor(BRAND_NAVY)),
        ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("FONTSIZE", (0,0), (-1,-1), 7.5),
        ("GRID", (0,0), (-1,-1), 0.3, colors.HexColor("#D8E0E8")),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F7FAFC")]),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
    ]))
    story += [ct, Spacer(1, 4 * mm)]

    story.append(Paragraph("3. Tous les emprunts enregistrés", h2))
    ltable = [["Membre", "Date", "Principal", "Taux", "Total dû", "Durée", "1ère échéance", "Statut"]]
    for _, r in data["loans"].iterrows():
        ltable.append([
            str(r.get("full_name", "")), str(r.get("loan_date", "")), money(r.get("principal", 0)),
            f"{float(r.get('interest_rate', 0)):.2f} %", money(r.get("total_due", 0)),
            f"{r.get('duration_months', 0)} mois", str(r.get("first_due_date", "")), str(r.get("status", ""))
        ])
    if len(ltable) == 1:
        ltable.append(["Aucun", "-", money(0), "0 %", money(0), "-", "-", "-"])
    lt = Table(ltable, repeatRows=1, colWidths=[52*mm, 25*mm, 31*mm, 20*mm, 31*mm, 25*mm, 32*mm, 45*mm])
    lt.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor(BRAND_GREEN)),
        ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("FONTSIZE", (0,0), (-1,-1), 7.3),
        ("GRID", (0,0), (-1,-1), 0.3, colors.HexColor("#D8E0E8")),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F7FAFC")]),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
    ]))
    story += [lt, Spacer(1, 4 * mm)]

    story.append(Paragraph("4. Échéances et remboursements", h2))
    itable = [["Membre", "N° prêt", "Échéance", "Montant prévu", "Montant reçu", "Reste", "Date réception", "Note"]]
    for _, r in data["installments"].iterrows():
        itable.append([
            str(r.get("full_name", "")), str(r.get("loan_id", "")), str(r.get("due_date", "")),
            money(r.get("amount_due", 0)), money(r.get("amount_paid", 0)), money(r.get("remaining", 0)),
            str(r.get("payment_date", "")), str(r.get("note", "") or "")
        ])
    if len(itable) == 1:
        itable.append(["Aucune", "-", "-", money(0), money(0), money(0), "-", ""])
    it = Table(itable, repeatRows=1, colWidths=[48*mm, 22*mm, 28*mm, 32*mm, 32*mm, 27*mm, 30*mm, 60*mm])
    it.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor(BRAND_NAVY)),
        ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("FONTSIZE", (0,0), (-1,-1), 7.2),
        ("GRID", (0,0), (-1,-1), 0.3, colors.HexColor("#D8E0E8")),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F7FAFC")]),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
    ]))
    story.append(it)
    story.append(Spacer(1, 7 * mm))
    story.append(Paragraph("Signature de l'administrateur", small))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("<b>Abdou Latif Diouf</b>", ParagraphStyle("GlobalSignature", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=12, textColor=colors.HexColor(BRAND_NAVY))))

    def footer(canvas, doc):
        canvas.saveState()
        page_w, page_h = landscape(A4)
        canvas.setFillColor(colors.HexColor(BRAND_NAVY))
        canvas.rect(0, page_h - 5 * mm, page_w, 5 * mm, stroke=0, fill=1)
        canvas.setFillColor(colors.HexColor(BRAND_GOLD))
        canvas.rect(0, page_h - 6.5 * mm, page_w * 0.28, 1.5 * mm, stroke=0, fill=1)
        canvas.setStrokeColor(colors.HexColor(BRAND_BLUE))
        canvas.setLineWidth(1.1)
        canvas.line(10 * mm, 10 * mm, page_w - 10 * mm, 10 * mm)
        canvas.setFont("Helvetica-Bold", 7)
        canvas.setFillColor(colors.HexColor(BRAND_NAVY))
        canvas.drawString(10 * mm, 5.5 * mm, "ÉPARGNE ÉTUDIANT  •  RAPPORT GLOBAL")
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#687A90"))
        canvas.drawRightString(page_w - 10 * mm, 5.5 * mm, f"Page {doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    buffer.seek(0)
    return buffer.getvalue()


# ============================================================
# INTERFACE
# ============================================================

_db_fingerprint = "|".join([SUPABASE_HOST, SUPABASE_PORT, SUPABASE_DATABASE, SUPABASE_USER, SUPABASE_PASSWORD[:8] if SUPABASE_PASSWORD else ""])
try:
    init_db(_db_fingerprint)
except Exception:
    st.error("❌ Connexion au service impossible pour le moment.")
    st.info("Vérifiez la configuration Supabase et redémarrez l'application.")
    st.stop()

if "user" not in st.session_state:
    st.session_state.user = None

# Sécurité de session : déconnexion automatique après inactivité.
enforce_session_security()

if st.session_state.pop("auth_timeout_message", False):
    st.warning("Votre session a été fermée automatiquement après une période d'inactivité. Reconnectez-vous.")

if st.session_state.user is None:

    st.markdown(
        """<style>
        [data-testid="stSidebar"] {display:none;}
        [data-testid="stMainBlockContainer"] {max-width:1180px;}
        </style>""",
        unsafe_allow_html=True,
    )

    st.markdown('<div class="login-shell">', unsafe_allow_html=True)
    left, right = st.columns([1.08, 0.92], gap="large")

    with left:
        st.markdown('<div class="login-card">', unsafe_allow_html=True)
        if ASSET_IMAGE.exists():
            st.markdown(asset_image_html("login-photo"), unsafe_allow_html=True)
        else:
            st.markdown(
                """<div class="login-photo"><div style="text-align:center;padding:30px;">
                <div style="font-size:5rem;">💰</div>
                <div style="font-size:1.4rem;font-weight:900;color:#122A55;">Épargne Étudiant</div>
                </div></div>""",
                unsafe_allow_html=True,
            )
        st.markdown('</div>', unsafe_allow_html=True)

    with right:
        st.markdown('<div class="login-card login-panel">', unsafe_allow_html=True)
        st.markdown('<div class="login-badge">Gestion financière étudiante</div>', unsafe_allow_html=True)
        st.markdown('<div class="login-title">Petits efforts,<br>grands projets !</div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="login-subtitle">Gérez simplement les membres, les cotisations, les prêts et les rappels de votre groupe étudiant.</div>',
            unsafe_allow_html=True,
        )
        login_tab_admin, login_tab_member = st.tabs(["👨‍💼 Administrateur", "👤 Membre"])

        with login_tab_admin:
            with st.form("login_form_admin", clear_on_submit=False):
                username = st.text_input("Nom d'utilisateur", placeholder="Identifiant administrateur", key="admin_login_username")
                password = st.text_input("Mot de passe", type="password", placeholder="Mot de passe", key="admin_login_password")
                submitted = st.form_submit_button("Se connecter", type="primary", use_container_width=True)
                if submitted:
                    locked, remaining = login_is_locked()
                    if locked:
                        st.error(f"Trop de tentatives. Réessayez dans environ {remaining} seconde(s).")
                    else:
                        try:
                            user = authenticate(username, password)
                        except Exception:
                            # Ne jamais afficher au téléphone le détail SQL/configuration.
                            st.error("Connexion impossible pour le moment. Réessayez.")
                            user = None
                        if user:
                            user["role"] = "admin"
                            mark_authenticated(user)
                            audit_log("Connexion", "session", user.get("id"), "Connexion administrateur réussie", actor=user)
                            st.rerun()
                        else:
                            register_failed_login()
                            st.error("Identifiants administrateur incorrects.")

        with login_tab_member:
            with st.form("login_form_member", clear_on_submit=False):
                member_username = st.text_input("Identifiant membre", placeholder="Identifiant qui vous a été remis", key="member_login_username")
                member_password = st.text_input("Mot de passe membre", type="password", placeholder="Votre mot de passe", key="member_login_password")
                member_submitted = st.form_submit_button("Accéder à mon compte", type="primary", use_container_width=True)
                if member_submitted:
                    locked, remaining = login_is_locked()
                    if locked:
                        st.error(f"Trop de tentatives. Réessayez dans environ {remaining} seconde(s).")
                    else:
                        try:
                            user = authenticate_member(member_username, member_password)
                        except Exception:
                            st.error("Connexion membre impossible pour le moment. Réessayez.")
                            user = None
                        if user:
                            audit_log("Connexion", "session", user.get("id"), "Connexion membre réussie", actor=user)
                            mark_authenticated(user)
                            st.rerun()
                        else:
                            register_failed_login()
                            st.error("Identifiant ou mot de passe membre incorrect, ou compte désactivé.")

            with st.expander("🆘 Accès oublié ? Signaler le problème à l'administrateur"):
                st.caption("Si vous ne pouvez plus vous connecter, indiquez vos informations d'identification. L'administrateur vérifiera votre identité et pourra définir un nouvel accès et un nouveau mot de passe.")
                with st.form("member_access_recovery_form", clear_on_submit=True):
                    recovery_name = st.text_input("Nom complet", key="recovery_name")
                    recovery_phone = st.text_input("Numéro de téléphone / WhatsApp", key="recovery_phone")
                    recovery_username = st.text_input("Ancien identifiant (si vous vous en souvenez)", key="recovery_username")
                    recovery_reason = st.text_area("Message à l'administrateur", placeholder="Ex. : j'ai oublié mon mot de passe...", key="recovery_reason")
                    recovery_submit = st.form_submit_button("📨 Signaler l'oubli", use_container_width=True)
                    if recovery_submit:
                        try:
                            create_member_access_request(recovery_name, recovery_phone, recovery_username, recovery_reason)
                            st.success("Votre demande a été transmise à l'administrateur. Il pourra vérifier votre identité puis définir de nouveaux identifiants.")
                        except Exception as exc:
                            st.error(str(exc))

        st.markdown(
            '<div class="info-card">🔒 Vos données d’épargne, de cotisations et de prêts sont enregistrées dans la base configurée par l’administrateur.</div>',
            unsafe_allow_html=True,
        )
        st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('</div>', unsafe_allow_html=True)
    st.stop()

# ============================================================
# BARRE DE NAVIGATION SUPÉRIEURE
# ============================================================

user_role = st.session_state.user.get("role", "admin")
st.session_state.auth_last_activity = time.time()

# Navigation principale en haut de page : aucun menu latéral.
st.markdown(
    """
    <style>
    /* Supprime complètement l'ancien panneau latéral. */
    [data-testid="stSidebar"] {
        display: none !important;
    }

    /* La zone principale reprend toute la largeur. */
    [data-testid="stAppViewContainer"] > .main {
        margin-left: 0 !important;
    }

    /* Protection supplémentaire contre les éléments d'interface Streamlit
       réinjectés lors d'un changement de page/rerun sur mobile. */
    [data-testid="stHeader"],
    [data-testid="stToolbar"],
    [data-testid="stDecoration"],
    [data-testid="stStatusWidget"],
    [data-testid="stAppDeployButton"],
    [data-testid="stDeployButton"],
    [data-testid="stMainMenu"],
    #MainMenu,
    footer {
        display: none !important;
        visibility: hidden !important;
        pointer-events: none !important;
    }

    .top-navigation {
        position: sticky;
        top: 0;
        z-index: 999;
        margin: -1rem -1rem 1.25rem -1rem;
        padding: 12px 20px 10px 20px;
        background: rgba(255,255,255,.96);
        backdrop-filter: blur(16px);
        -webkit-backdrop-filter: blur(16px);
        border-bottom: 1px solid rgba(18,42,85,.10);
        box-shadow: 0 8px 24px rgba(18,42,85,.08);
    }

    .top-brand {
        display: flex;
        align-items: center;
        gap: 10px;
        min-height: 42px;
    }

    .top-brand-icon {
        font-size: 1.9rem;
        line-height: 1;
    }

    .top-brand-name {
        color: #122A55;
        font-size: 1.12rem;
        font-weight: 900;
        line-height: 1.1;
    }

    .top-brand-subtitle {
        color: #64748B;
        font-size: .72rem;
        margin-top: 2px;
    }

    /* Style du radio horizontal utilisé comme menu. */
    div[data-testid="stRadio"] > label {
        display: none;
    }

    div[data-testid="stRadio"] > div {
        gap: 5px !important;
        flex-wrap: wrap !important;
    }

    div[data-testid="stRadio"] [role="radiogroup"] {
        gap: 5px !important;
        flex-wrap: wrap !important;
    }

    div[data-testid="stRadio"] label {
        border-radius: 999px !important;
        padding: 7px 13px !important;
        border: 1px solid transparent !important;
        transition: all .18s ease;
    }

    div[data-testid="stRadio"] label:hover {
        background: #EEF7FD !important;
        border-color: rgba(18,42,85,.10) !important;
    }

    .top-user {
        text-align: right;
        color: #475569;
        font-size: .78rem;
        padding-top: 4px;
    }

    @media (max-width: 900px) {
        .top-navigation {
            margin-left: -0.5rem;
            margin-right: -0.5rem;
            padding-left: 10px;
            padding-right: 10px;
        }
        .top-user {
            text-align: left;
            margin-top: 4px;
        }
    }
    </style>
    """,
    unsafe_allow_html=True,
)

if user_role == "member":
    # Espace membre : navigation supérieure fixe, sans barre latérale.
    st.markdown(
        """
        <style>
        [data-testid="stSidebar"] { display:none !important; }
        [data-testid="stAppViewContainer"] > .main { margin-left:0 !important; }
        [data-testid="stHeader"] { background: transparent !important; }
        .member-topbar { position: sticky; top: 0; z-index: 999; width: 100%; background: rgba(255,255,255,.97); border: 1px solid #dbe7f3; border-radius: 0 0 18px 18px; box-shadow: 0 8px 24px rgba(18,42,85,.10); padding: 12px 16px 10px 16px; margin-bottom: 20px; backdrop-filter: blur(12px); }
        .member-brand { display:flex; align-items:center; gap:10px; min-height:46px; }
        .member-brand-icon { width:42px; height:42px; border-radius:13px; display:flex; align-items:center; justify-content:center; background:linear-gradient(135deg,#0d6efd,#174ea6); color:#fff; font-size:21px; box-shadow:0 6px 16px rgba(13,110,253,.25); }
        .member-brand-name { font-weight:800; color:#122a55; font-size:1rem; line-height:1.1; }
        .member-brand-sub { color:#64748b; font-size:.72rem; margin-top:3px; }
        .member-profile { display:flex; align-items:center; justify-content:flex-end; gap:9px; min-height:46px; }
        .member-avatar { width:40px; height:40px; border-radius:50%; display:flex; align-items:center; justify-content:center; background:#e7f1ff; border:2px solid #c8ddf7; color:#174ea6; font-weight:800; font-size:16px; }
        .member-profile-name { color:#122a55; font-weight:800; font-size:.82rem; text-align:right; }
        .member-profile-role { color:#64748b; font-size:.68rem; text-align:right; margin-top:2px; }
        .member-guide-top { background:linear-gradient(135deg,#f0f7ff,#f8fbff); border:1px solid #d7e7f6; border-radius:13px; padding:9px 12px; margin-top:9px; color:#475569; font-size:.76rem; line-height:1.4; }
        .member-guide-top strong { color:#174ea6; }
        @media (max-width: 900px) { .member-topbar { padding:10px; border-radius:0 0 14px 14px; } .member-profile { justify-content:flex-start; margin-top:7px; } .member-profile-name, .member-profile-role { text-align:left; } }
        </style>
        """,
        unsafe_allow_html=True,
    )

    member_pages = [
        "🏠 Accueil", "💰 Mes cotisations", "💳 Mes emprunts", "📅 Mes échéances",
        "📝 Demander un emprunt", "🔔 Mes rappels", "💬 Messages & réclamations",
        "🗳️ Votes / droit de veto", "🔐 Mon accès", "❓ Guide",
    ]
    member_page_map = {
        "🏠 Accueil": "member_home", "💰 Mes cotisations": "member_tab_1",
        "💳 Mes emprunts": "member_tab_2", "📅 Mes échéances": "member_tab_3",
        "📝 Demander un emprunt": "member_tab_4", "🔔 Mes rappels": "member_tab_5",
        "💬 Messages & réclamations": "member_tab_6", "🗳️ Votes / droit de veto": "member_tab_7",
        "🔐 Mon accès": "member_tab_8", "❓ Guide": "member_guide",
    }

    current_member_name = safe_display_text(st.session_state.user.get("full_name", "Membre"))
    initials = "".join([part[:1] for part in current_member_name.split()[:2]]).upper() or "M"

    st.markdown('<div class="member-topbar">', unsafe_allow_html=True)
    brand_col, profile_col = st.columns([2.5, 1.5], vertical_alignment="center")
    with brand_col:
        st.markdown(
            """
            <div class="member-brand"><div class="member-brand-icon">🐷</div><div>
            <div class="member-brand-name">Épargne Étudiant</div>
            <div class="member-brand-sub">Votre espace personnel d'épargne et de suivi</div>
            </div></div>
            """,
            unsafe_allow_html=True,
        )
    with profile_col:
        st.markdown(
            f'''<div class="member-profile"><div><div class="member-profile-name">{current_member_name}</div><div class="member-profile-role">👤 Membre connecté</div></div><div class="member-avatar">{safe_display_text(initials)}</div></div>''',
            unsafe_allow_html=True,
        )

    member_page = st.radio("Navigation membre", member_pages, horizontal=True, label_visibility="collapsed", key="member_top_navigation")

    action_col1, action_col2, action_col3, action_col4 = st.columns([1.05, 1.05, 1.05, 5.85])
    with action_col1:
        if st.button("🔄 Actualiser", use_container_width=True, key="member_top_refresh"):
            refresh_application_data(); st.rerun()
    with action_col2:
        if st.button("👤 Profil", use_container_width=True, key="member_top_profile"):
            st.session_state["member_requested_section"] = "member_tab_8"; st.rerun()
    with action_col3:
        if st.button("↪ Sortir", use_container_width=True, key="member_top_logout"):
            audit_log("Déconnexion", "session", None, "Déconnexion membre"); clear_auth_session(); st.rerun()
    with action_col4:
        st.markdown(
            """<div class="member-guide-top"><strong>📘 Guide rapide :</strong> Cotisations pour vos versements · Emprunts pour vos demandes et décisions · Échéances pour vos remboursements · Messages pour contacter l'administration · Votes pour les demandes soumises aux membres · Profil pour gérer votre accès.</div>""",
            unsafe_allow_html=True,
        )
    st.markdown('</div>', unsafe_allow_html=True)
    st.session_state["member_requested_section"] = member_page_map.get(member_page, "member_home")
    page = "Mon compte"

else:
    # Administration : barre supérieure conservée, sans panneau latéral.
    st.markdown(
        """
        <style>
        [data-testid="stSidebar"] { display:none !important; }
        [data-testid="stAppViewContainer"] > .main { margin-left:0 !important; }
        </style>
        """,
        unsafe_allow_html=True,
    )
    st.markdown('<div class="top-navigation">', unsafe_allow_html=True)
    brand_col, user_col = st.columns([2.4, 1.2], vertical_alignment="center")
    with brand_col:
        st.markdown(
            """
            <div class="top-brand">
                <div class="top-brand-icon">🐷</div>
                <div>
                    <div class="top-brand-name">Épargne Étudiant</div>
                    <div class="top-brand-subtitle">Petits efforts, grands projets</div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with user_col:
        safe_user_name = safe_display_text(st.session_state.user.get("full_name", "Administrateur"))
        st.markdown(f'<div class="top-user">👤 <strong>{safe_user_name}</strong></div>', unsafe_allow_html=True)
    pages = [
        "Tableau de bord", "Membres", "Cotisations", "Emprunts", "Rappels WhatsApp",
        "Communication", "Rapport global", "Bulletins PDF", "Administrateurs", "Audits"
    ]
    page = st.radio("Menu principal", pages, horizontal=True, label_visibility="collapsed", key="top_navigation_page")
    action_col1, action_col2, action_col3 = st.columns([1, 1, 5])
    with action_col1:
        if st.button("🔄 Actualiser", use_container_width=True, key="top_refresh"):
            refresh_application_data(); st.rerun()
    with action_col2:
        if st.button("↪ Déconnexion", use_container_width=True, key="top_logout"):
            audit_log("Déconnexion", "session", None, "Déconnexion administrateur")
            clear_auth_session(); st.rerun()
    st.caption("🟢 Supabase PostgreSQL connecté" if use_supabase() else "🔴 Supabase PostgreSQL non configuré")
    st.markdown('</div>', unsafe_allow_html=True)

# ============================================================
# TABLEAU DE BORD
# ============================================================

if page == "Mon compte" and user_role == "member":
    member_account_page(int(st.session_state.user["member_id"]))

elif page == "Tableau de bord":

    dashboard()


# ============================================================
# MEMBRES
# ============================================================

elif page == "Membres":

    brand_hero("Les membres", "Chaque étudiant avance à son rythme, avec un objectif clair.")

    with st.expander(
        "➕ Ajouter un membre",
        expanded=True
    ):

        with st.form("add_member_form"):

            name = st.text_input(
                "Nom complet"
            )

            phone = st.text_input(
                "Numéro WhatsApp",
                placeholder="77 752 19 69"
            )

            target = st.number_input(
                "Objectif mensuel",
                min_value=0.0,
                step=1000.0
            )

            notes = st.text_area(
                "Note"
            )

            submit = st.form_submit_button(
                "Ajouter"
            )

            if submit:

                try:

                    new_member_id = add_member(
                        name,
                        phone,
                        target,
                        notes
                    )
                    refresh_application_data()
                    st.session_state["member_flash"] = (
                        f"Membre ajouté avec succès — ID {new_member_id}."
                    )
                    st.rerun()

                except Exception as exc:

                    st.error(str(exc))

    member_flash = st.session_state.pop("member_flash", None)
    if member_flash:
        st.success(member_flash)

    st.divider()

    df = get_members(False)

    if df.empty:
        st.warning("Aucun membre trouvé dans la base utilisée par l'application.")
        if use_supabase():
            try:
                with db() as con:
                    count_row = con.execute(
                        "SELECT COUNT(*) AS total FROM public.members"
                    ).fetchone()
                total_db = int(count_row["total"]) if count_row else 0
                st.caption(
                    f"Diagnostic Supabase : {total_db} ligne(s) présente(s) "
                    "dans public.members."
                )
            except Exception as exc:
                st.error(f"Lecture de public.members impossible : {exc}")

    st.dataframe(
        df,
        use_container_width=True,
        hide_index=True
    )

    if not df.empty:

        st.subheader("Modifier un membre")

        options = build_member_options(df)

        option_labels = list(options.keys())
        if not option_labels:
            st.warning("Aucun membre sélectionnable.")
            st.stop()

        selected = st.selectbox(
            "Membre",
            option_labels,
            index=0
        )

        member_id = options.get(selected)
        if member_id is None:
            st.warning("Le membre sélectionné n'est plus disponible. Actualisez la page.")
            st.stop()

        row = df[
            df["id"] == member_id
        ].iloc[0]

        with st.form("edit_member_form"):

            name = st.text_input(
                "Nom",
                value=str(row["full_name"])
            )

            phone = st.text_input(
                "WhatsApp",
                value=str(row["phone"])
            )

            target = st.number_input(
                "Objectif mensuel",
                min_value=0.0,
                value=float(row["monthly_target"] or 0),
                step=1000.0
            )

            notes = st.text_area(
                "Note",
                value=str(row["notes"] or "")
            )

            active = st.checkbox(
                "Membre actif",
                value=bool(row["active"])
            )

            save = st.form_submit_button(
                "Enregistrer"
            )

            if save:

                update_member(
                    member_id,
                    name,
                    phone,
                    target,
                    notes,
                    active
                )

                st.success(
                    "Membre modifié."
                )

                st.rerun()

        st.divider()
        st.subheader("🗑️ Supprimer le membre")
        st.warning("La suppression retire le membre et ses cotisations, emprunts, échéances, votes, messages et rappels associés. Les demandes d'accès conservées perdent seulement leur lien avec ce membre.")
        delete_member_confirm = st.checkbox("Je confirme la suppression définitive de ce membre et de ses données associées.", key=f"confirm_delete_member_{member_id}")
        if st.button("🗑️ Supprimer définitivement ce membre", key=f"delete_member_{member_id}", type="secondary", disabled=not delete_member_confirm):
            try:
                delete_member(member_id)
                st.success("Membre et données associées supprimés.")
                st.rerun()
            except Exception as exc:
                st.error(f"Suppression impossible : {exc}")


# ============================================================
# COTISATIONS
# ============================================================

elif page == "Cotisations":
    brand_hero("Les cotisations", "Enregistrez, consultez et modifiez chaque versement.", compact=True)
    mdf = get_members(True)
    if mdf.empty:
        st.warning("Aucun membre actif trouvé.")
    else:
        member_options = build_member_options(mdf)
        with st.form("contribution_form"):
            selected = st.selectbox("Membre", list(member_options.keys()), key="new_contribution_member")
            payment_date = st.date_input("Date réelle du paiement", value=date.today())
            amount = st.number_input("Montant réellement versé", min_value=0.01, step=500.0)
            note = st.text_input("Note")
            submit = st.form_submit_button("Enregistrer la cotisation")
            if submit:
                try:
                    add_contribution(member_options[selected], payment_date, amount, note)
                    st.success("Cotisation enregistrée.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))
        st.divider()
        cdf = contributions()
        st.subheader("📋 Historique des cotisations")
        display = cdf.copy()
        if not display.empty:
            display['Montant'] = pd.to_numeric(display['amount'], errors='coerce').fillna(0).map(money)
            display = display.rename(columns={'full_name':'Membre','payment_date':'Date','month_label':'Mois','note':'Note'})[['id','Membre','Date','Mois','Montant','Note']]
        st.dataframe(display, use_container_width=True, hide_index=True)
        if not cdf.empty:
            copts = {f"#{safe_int_id(r['id'])} — {r['full_name']} — {money(r['amount'])} — {r['payment_date']}": safe_int_id(r['id']) for _,r in cdf.iterrows() if safe_int_id(r.get('id')) is not None}
            selected_c = st.selectbox("Cotisation à modifier", list(copts.keys()), key="edit_contribution_select")
            cid = copts[selected_c]
            crow = cdf[cdf['id'].map(safe_int_id)==cid].iloc[0]
            with st.form("edit_contribution_form"):
                edit_date = st.date_input("Date", value=pd.to_datetime(crow['payment_date']).date())
                edit_amount = st.number_input("Montant", min_value=0.01, value=float(crow['amount']), step=500.0)
                edit_note = st.text_input("Note", value=str(crow['note'] or ''))
                save_c = st.form_submit_button("💾 Modifier la cotisation")
                if save_c:
                    try:
                        update_contribution(cid, edit_date, edit_amount, edit_note)
                        st.success("Cotisation modifiée.")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))

            st.divider()
            delete_c_confirm = st.checkbox("Je confirme la suppression définitive de cette cotisation.", key=f"confirm_delete_contribution_{cid}")
            if st.button("🗑️ Supprimer cette cotisation", key=f"delete_contribution_{cid}", disabled=not delete_c_confirm):
                try:
                    delete_contribution(cid)
                    st.success("Cotisation supprimée.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Suppression impossible : {exc}")


# ============================================================
# EMPRUNTS
# ============================================================

elif page == "Emprunts":
    brand_hero("Les emprunts", "Prêts, échéances, remboursements et historique de paiement au même endroit.", compact=True)
    mdf = get_members(True)
    if mdf.empty:
        st.warning("Aucun membre actif trouvé.")
    else:
        options = build_member_options(mdf)
        with st.form("loan_form"):
            selected = st.selectbox("Membre", list(options.keys()), key="new_loan_member")
            member_id = options.get(selected)
            loan_date = st.date_input("Date du prêt", value=date.today())
            principal = st.number_input("Montant du prêt", min_value=1.0, step=1000.0)
            rate = st.number_input("Taux d'intérêt total (%)", min_value=0.0, step=0.5)
            duration = st.number_input("Nombre d'échéances", min_value=1, max_value=60, value=1)
            first_due_date = st.date_input("Première échéance", value=date.today())
            note = st.text_input("Note")
            submit = st.form_submit_button("Enregistrer le prêt")
            if submit:
                try:
                    create_loan(member_id, loan_date, principal, rate, duration, first_due_date, note)
                    st.success("Prêt enregistré directement par l'administration. Aucun vote n'est créé automatiquement.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))

        st.divider()
        request_df = member_loan_requests()
        st.subheader("📨 Demandes d'emprunt soumises par les membres")
        if request_df.empty:
            st.info("Aucune demande d'emprunt membre en attente de traitement.")
        else:
            request_options = {
                f"#{safe_int_id(r['id'])} — {r['full_name']} — {money(r['principal'])} — {r['status']}": safe_int_id(r['id'])
                for _, r in request_df.iterrows() if safe_int_id(r.get('id')) is not None
            }
            selected_request_label = st.selectbox("Demande à examiner", list(request_options.keys()), key="admin_member_loan_request_select")
            selected_request_id = request_options[selected_request_label]
            request_row = request_df[request_df['id'].map(safe_int_id) == selected_request_id].iloc[0]
            st.markdown(f"**Membre :** {request_row['full_name']} · **Montant :** {money(request_row['principal'])} · **Échéances :** {int(request_row['duration_months'])}")
            if request_row.get('note'):
                st.caption(f"Motif du membre : {request_row['note']}")
            req_idf = get_installments(selected_request_id).copy()
            if not req_idf.empty:
                req_idf['Statut'] = [installment_status(r['due_date'], r['amount_due'], r['amount_paid']) for _, r in req_idf.iterrows()]
                req_show = req_idf.rename(columns={'installment_number':'Échéance #','due_date':'Date proposée','amount_due':'Somme proposée'})
                req_show['Somme proposée'] = req_show['Somme proposée'].map(money)
                st.dataframe(req_show[['Échéance #','Date proposée','Somme proposée','Statut']], use_container_width=True, hide_index=True)

            with st.form(f"admin_review_member_request_form_{selected_request_id}"):
                review_decision = st.selectbox(
                    "Décision administrative",
                    ["Désapprouvé", "Approuvé"],
                    key=f"admin_review_decision_{selected_request_id}"
                )
                if review_decision == "Approuvé":
                    review_action = st.selectbox(
                        "Après l'approbation — choisissez explicitement le circuit",
                        ["— Choisir —", "Soumettre aux votes", "Approbation exceptionnelle"],
                        index=0,
                        key=f"admin_review_action_{selected_request_id}"
                    )
                    if review_action == "— Choisir —":
                        review_action = None
                    note_label = (
                        "Motif de l'approbation exceptionnelle (obligatoire)"
                        if review_action == "Approbation exceptionnelle"
                        else "Justification / remarque administrative (facultative)"
                    )
                else:
                    review_action = None
                    note_label = "Justification du désapprouvé — obligatoire"

                review_note = st.text_area(
                    note_label,
                    value="",
                    placeholder=(
                        "Expliquez obligatoirement la décision de désapprobation…"
                        if review_decision == "Désapprouvé"
                        else "Motif, condition ou remarque administrative…"
                    ),
                    height=100,
                    key=f"admin_review_note_{selected_request_id}"
                )
                review_submit = st.form_submit_button("💾 Enregistrer la décision", type="primary")
                if review_submit:
                    try:
                        admin_review_member_loan_request(
                            selected_request_id, review_decision, review_action, review_note
                        )
                        if review_decision == "Désapprouvé":
                            st.success("Demande désapprouvée : elle est définitivement refusée.")
                        elif review_action == "Soumettre aux votes":
                            st.success("Demande approuvée par l'administration et soumise aux votes des membres.")
                        else:
                            st.success("Prêt confirmé par approbation administrative exceptionnelle.")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))

            if str(request_row.get("status") or "") == "Bloqué par un veto":
                st.warning("🛑 Cette demande a été bloquée par un veto. Elle reste ici afin que l'administration puisse prendre une décision explicite.")
            st.caption("Désapprouvé = refus définitif. Approuvé = seconde validation par les membres ou approbation exceptionnelle immédiate.")

        st.divider()
        ldf = loans()
        st.subheader("📋 Historique des emprunts")
        st.dataframe(ldf, use_container_width=True, hide_index=True)

        if not ldf.empty:
            st.subheader("🗳️ État des validations / vetos")
            vote_summary = loan_vote_summaries()
            if vote_summary.empty:
                st.info("Aucun prêt n'est actuellement dans le circuit de vote.")
            else:
                vote_summary["Montant"] = vote_summary["principal"].map(money)
                vote_summary = vote_summary.rename(columns={
                    "loan_id":"Prêt", "full_name":"Bénéficiaire", "status":"Statut",
                    "approvals":"Approuvés", "vetoes":"Vetos", "pending":"En attente"
                })
                st.dataframe(
                    vote_summary[["Prêt","Bénéficiaire","Montant","Statut","Approuvés","Vetos","En attente"]],
                    use_container_width=True, hide_index=True
                )

        if not ldf.empty:
            loan_options = {f"#{safe_int_id(r['id'])} — {r['full_name']} — {money(r['principal'])}": safe_int_id(r['id']) for _,r in ldf.iterrows() if safe_int_id(r.get('id')) is not None}
            selected_loan_label = st.selectbox("Prêt à gérer", list(loan_options.keys()), key="manage_loan_select")
            loan_id = loan_options[selected_loan_label]
            loan_row = ldf[ldf['id'].map(safe_int_id)==loan_id].iloc[0]

            with st.expander("✏️ Modifier le prêt", expanded=False):
                member_opts = build_member_options(mdf)
                current_member_label = next((k for k,v in member_opts.items() if v == safe_int_id(loan_row['member_id'])), list(member_opts.keys())[0])
                with st.form("edit_loan_form"):
                    edit_member_label = st.selectbox("Membre", list(member_opts.keys()), index=list(member_opts.keys()).index(current_member_label))
                    edit_loan_date = st.date_input("Date du prêt", value=pd.to_datetime(loan_row['loan_date']).date())
                    edit_principal = st.number_input("Montant du prêt", min_value=1.0, value=float(loan_row['principal']), step=1000.0)
                    edit_rate = st.number_input("Taux d'intérêt total (%)", min_value=0.0, value=float(loan_row['interest_rate']), step=0.5)
                    edit_duration = st.number_input("Nombre d'échéances", min_value=1, max_value=60, value=int(loan_row['duration_months']))
                    edit_first_due = st.date_input("Première échéance", value=pd.to_datetime(loan_row['first_due_date']).date())
                    edit_note = st.text_input("Note", value=str(loan_row['note'] or ''))
                    save_loan = st.form_submit_button("💾 Enregistrer les modifications")
                    if save_loan:
                        try:
                            update_loan(loan_id, member_opts[edit_member_label], edit_loan_date, edit_principal, edit_rate, edit_duration, edit_first_due, edit_note)
                            st.success("Prêt modifié.")
                            st.rerun()
                        except Exception as exc:
                            st.error(str(exc))

            st.divider()
            st.subheader("🗑️ Supprimer le prêt")
            st.warning("La suppression retire définitivement le prêt, ses échéances et ses votes. Elle ne supprime pas le membre ni ses autres données.")
            delete_loan_confirm = st.checkbox("Je confirme la suppression définitive de ce prêt et de ses échéances.", key=f"confirm_delete_loan_{loan_id}")
            if st.button("🗑️ Supprimer définitivement ce prêt", key=f"delete_loan_{loan_id}", disabled=not delete_loan_confirm):
                try:
                    delete_loan(loan_id)
                    st.success("Prêt, échéances et votes supprimés.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Suppression impossible : {exc}")

            idf = get_installments(loan_id).copy()
            if not idf.empty:
                idf['Statut'] = [installment_status(r['due_date'], r['amount_due'], r['amount_paid']) for _,r in idf.iterrows()]
                idf['Reste'] = (pd.to_numeric(idf['amount_due'], errors='coerce').fillna(0)-pd.to_numeric(idf['amount_paid'], errors='coerce').fillna(0)).clip(lower=0)
                st.subheader("📅 Historique des paiements selon les échéances")
                hist = idf.rename(columns={'installment_number':'Échéance #','due_date':'Date prévue','amount_due':'Montant prévu','amount_paid':'Montant remboursé','payment_date':'Date remboursement','note':'Note'})
                hist['Montant prévu'] = hist['Montant prévu'].map(money); hist['Montant remboursé'] = hist['Montant remboursé'].map(money); hist['Reste'] = hist['Reste'].map(money)
                st.dataframe(hist[['Échéance #','Date prévue','Montant prévu','Montant remboursé','Reste','Date remboursement','Statut','Note']], use_container_width=True, hide_index=True)

                inst_options = {f"Échéance #{int(r['installment_number'])} — {r['due_date']} — {money(r['amount_due'])}": safe_int_id(r['id']) for _,r in idf.iterrows() if safe_int_id(r.get('id')) is not None}
                selected_inst_label = st.selectbox("Échéance à modifier / rembourser", list(inst_options.keys()), key="manage_installment_select")
                installment_id = inst_options[selected_inst_label]
                selected_row = idf[idf['id'].map(safe_int_id)==installment_id].iloc[0]

                with st.form("edit_installment_form"):
                    dval = pd.to_datetime(selected_row['due_date']).date()
                    edit_due = st.date_input("Échéance (date modifiable)", value=dval)
                    edit_due_amount = st.number_input("Montant de l'échéance", min_value=0.01, value=float(selected_row['amount_due']), step=500.0)
                    edit_paid = st.number_input("Montant remboursé", min_value=0.0, value=float(selected_row['amount_paid'] or 0), step=500.0)
                    current_pay_date = pd.to_datetime(selected_row['payment_date']).date() if pd.notna(selected_row['payment_date']) and str(selected_row['payment_date']).strip() else date.today()
                    edit_pay_date = st.date_input("Date du remboursement", value=current_pay_date)
                    edit_inst_note = st.text_input("Note", value=str(selected_row['note'] or ''))
                    c1,c2 = st.columns(2)
                    save_inst = c1.form_submit_button("💾 Enregistrer échéance / paiement")
                    clear_payment = c2.form_submit_button("↩️ Marquer non payé")
                    if save_inst or clear_payment:
                        try:
                            if clear_payment:
                                update_installment(installment_id, edit_due, edit_due_amount, 0, None, edit_inst_note)
                            else:
                                update_installment(installment_id, edit_due, edit_due_amount, edit_paid, edit_pay_date, edit_inst_note)
                            st.success("Échéance et remboursement mis à jour.")
                            st.rerun()
                        except Exception as exc:
                            st.error(str(exc))

                st.divider()
                delete_inst_confirm = st.checkbox("Je confirme la suppression définitive de cette échéance.", key=f"confirm_delete_installment_{installment_id}")
                if st.button("🗑️ Supprimer cette échéance", key=f"delete_installment_{installment_id}", disabled=not delete_inst_confirm):
                    try:
                        delete_installment(installment_id)
                        st.success("Échéance supprimée et statut du prêt recalculé.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Suppression impossible : {exc}")

                total_due = float(pd.to_numeric(idf['amount_due'], errors='coerce').fillna(0).sum())
                total_paid = float(pd.to_numeric(idf['amount_paid'], errors='coerce').fillna(0).sum())
                c1,c2,c3 = st.columns(3)
                c1.metric("Total prévu", money(total_due))
                c2.metric("Total remboursé", money(total_paid))
                c3.metric("Reste à payer", money(max(total_due-total_paid,0)))


# ============================================================
# RAPPELS WHATSAPP
# ============================================================

elif page == "Rappels WhatsApp":
    brand_hero("Rappels WhatsApp & espace membre", "Envoyez les rappels sur WhatsApp et déposez automatiquement une copie dans l'espace membre.", compact=True)
    st.info(f"Numéro administratif configuré : +{WHATSAPP}")

    st.subheader("📅 Rappel mensuel des cotisations")
    if date.today().day == 8:
        st.success("Nous sommes le 8 : journée prévue pour les rappels mensuels.")
    if st.button("📨 Envoyer les rappels mensuels WhatsApp + espace membre"):
        mdf = get_members(True)
        results = []
        for _, row in mdf.iterrows():
            msg = contribution_message(row["full_name"])
            wa_status = "Non envoyé"
            try:
                wa = send_whatsapp(row["phone"], msg)
                wa_status = "Lien WhatsApp prêt"
                wa_sent = True
                wa_url = wa["url"]
            except Exception as exc:
                wa_sent = False
                wa_status = f"Erreur : {exc}"
                wa_url = ""
            create_member_reminder(row["id"], "cotisation", "Rappel de cotisation", msg, date.today(), wa_sent)
            results.append({"Membre": row["full_name"], "WhatsApp": wa_status, "Ouvrir WhatsApp": wa_url, "Espace membre": "Ajouté"})
        result_df = pd.DataFrame(results)
        st.dataframe(
            result_df,
            use_container_width=True,
            hide_index=True,
            column_config={"Ouvrir WhatsApp": st.column_config.LinkColumn("💬 Ouvrir WhatsApp", display_text="Envoyer le message")}
        )
        st.caption("Le lien ouvre WhatsApp avec le numéro et le message déjà remplis. Il suffit d'appuyer sur Envoyer dans WhatsApp.")

    st.divider()
    mdf = get_members(True)
    if not mdf.empty:
        member_options = build_member_options(mdf)
        selected = st.selectbox("Membre", list(member_options.keys()), key="reminder_member")
        member_id = member_options[selected]
        member_row = mdf[mdf['id'].map(safe_int_id)==member_id].iloc[0]

        tab_c, tab_r, tab_receipt, tab_installment_receipt, tab_p = st.tabs(["💰 Cotisation", "💳 Remboursement", "🧾 Reçu de cotisation", "✅ Réception d'échéance", "✍️ Remarque personnelle"])
        with tab_c:
            msg = contribution_message(member_row['full_name'])
            st.text_area("Message prérempli", value=msg, height=170, key="contribution_reminder_msg")
            c1, c2 = st.columns(2)
            with c1:
                if st.button("📱 WhatsApp", key="wa_contribution"):
                    try:
                        wa = send_whatsapp(member_row["phone"], msg)
                        create_member_reminder(member_id, "cotisation", "Rappel de cotisation", msg, date.today(), True)
                        st.success("WhatsApp est prêt avec le message rempli. Cliquez sur le bouton ci-dessous pour l'envoyer.")
                        st.link_button("💬 Ouvrir WhatsApp et envoyer", wa["url"], use_container_width=True)
                    except Exception as exc:
                        st.error(str(exc))
            with c2:
                if st.button("👤 Espace membre", key="space_contribution"):
                    create_member_reminder(member_id, "cotisation", "Rappel de cotisation", msg, date.today(), False)
                    st.success("Rappel ajouté à l'espace membre.")

        with tab_receipt:
            member_contributions = contributions(member_id)
            if member_contributions.empty:
                st.info("Aucune cotisation enregistrée pour ce membre : aucun reçu ne peut être préparé.")
            else:
                receipt_options = {
                    f"{_format_reminder_date(r.get('payment_date'))} — {money(float(pd.to_numeric(r.get('amount', 0), errors='coerce') or 0))} — {r.get('month_label') or 'Mois non précisé'} — #{safe_int_id(r.get('id'))}": r
                    for _, r in member_contributions.iterrows()
                }
                receipt_label = st.selectbox("Cotisation reçue", list(receipt_options.keys()), key="whatsapp_contribution_receipt")
                receipt_row = receipt_options[receipt_label]
                receipt_msg = contribution_receipt_message(member_row['full_name'], receipt_row.get('amount', 0), receipt_row.get('payment_date'), receipt_row.get('month_label'))
                st.text_area("Message de confirmation de réception", value=receipt_msg, height=190, key="contribution_receipt_msg")
                if st.button("📱 Préparer le reçu sur WhatsApp", key="wa_contribution_receipt"):
                    try:
                        wa = send_whatsapp(member_row["phone"], receipt_msg)
                        create_member_reminder(member_id, "recu_cotisation", "Reçu de réception de cotisation", receipt_msg, date.today(), True)
                        st.success("Le reçu est prêt dans WhatsApp. Vérifiez le message puis appuyez sur Envoyer.")
                        st.link_button("💬 Ouvrir WhatsApp et envoyer le reçu", wa["url"], use_container_width=True)
                    except Exception as exc:
                        st.error(str(exc))

        with tab_installment_receipt:
            paid_installments = all_installments()
            if paid_installments.empty:
                st.info("Aucun remboursement enregistré pour le moment.")
            else:
                paid_installments = paid_installments[paid_installments["member_id"].map(safe_int_id) == member_id].copy()
                paid_installments["amount_paid_num"] = pd.to_numeric(paid_installments.get("amount_paid"), errors="coerce").fillna(0)
                paid_installments = paid_installments[paid_installments["amount_paid_num"] > 0.01]
                if paid_installments.empty:
                    st.info("Aucune somme reçue sur les échéances de ce membre.")
                else:
                    paid_options = {
                        f"Échéance #{int(r['installment_number'])} — reçu {money(r['amount_paid_num'])} — {r.get('payment_date') or r.get('due_date')}": r
                        for _, r in paid_installments.iterrows()
                    }
                    paid_label = st.selectbox("Somme déjà reçue", list(paid_options.keys()), key="reminder_paid_installment")
                    paid_row = paid_options[paid_label]
                    received_msg = (
                        f"Bonjour {member_row['full_name']},\n\n"
                        f"Nous vous confirmons la réception de votre remboursement de {money(paid_row['amount_paid_num'])} "
                        f"pour l'échéance n°{int(paid_row['installment_number'])}.\n"
                        f"Date de réception : {_format_reminder_date(paid_row.get('payment_date') or paid_row.get('due_date'))}.\n\n"
                        f"Merci pour votre diligence et votre engagement.\n\nCordialement,\n{ADMIN_NAME}\nÉpargne Étudiant"
                    )
                    st.text_area("Message de confirmation de réception", value=received_msg, height=170, key="paid_installment_receipt_msg")
                    rc1, rc2 = st.columns(2)
                    with rc1:
                        if st.button("📱 WhatsApp", key="wa_paid_installment_receipt"):
                            try:
                                wa = send_whatsapp(member_row["phone"], received_msg)
                                create_member_reminder(member_id, "recu_remboursement", "Confirmation de réception d'échéance", received_msg, date.today(), True)
                                st.success("La confirmation est prête dans WhatsApp. Vérifiez puis appuyez sur Envoyer.")
                                st.link_button("💬 Ouvrir WhatsApp", wa["url"], use_container_width=True)
                            except Exception as exc:
                                st.error(str(exc))
                    with rc2:
                        if st.button("👤 Espace membre", key="space_paid_installment_receipt"):
                            create_member_reminder(member_id, "recu_remboursement", "Confirmation de réception d'échéance", received_msg, date.today(), False)
                            st.success("Confirmation ajoutée à l'espace membre.")

        with tab_r:
            rdf = all_installments()
            rdf = rdf[rdf['member_id'].map(safe_int_id)==member_id].copy() if not rdf.empty else rdf
            if rdf.empty:
                st.info("Aucune échéance de remboursement pour ce membre.")
            else:
                rdf['remaining'] = (pd.to_numeric(rdf['amount_due'], errors='coerce').fillna(0)-pd.to_numeric(rdf['amount_paid'], errors='coerce').fillna(0)).clip(lower=0)
                pending = rdf[rdf['remaining'] > 0.01].copy()
                if pending.empty:
                    st.success("Toutes les échéances de ce membre sont soldées.")
                else:
                    inst_options = {f"Échéance #{int(r['installment_number'])} — {r['due_date']} — reste {money(r['remaining'])}": r for _,r in pending.iterrows()}
                    chosen = st.selectbox("Échéance à rappeler", list(inst_options.keys()), key="reminder_installment")
                    rr = inst_options[chosen]
                    msg = loan_message(member_row['full_name'], float(rr['remaining']), pd.to_datetime(rr['due_date']).date())
                    st.text_area("Message prérempli de remboursement", value=msg, height=190, key="loan_reminder_msg")
                    c1, c2 = st.columns(2)
                    with c1:
                        if st.button("📱 WhatsApp", key="wa_loan"):
                            try:
                                wa = send_whatsapp(member_row["phone"], msg)
                                create_member_reminder(member_id, "remboursement", "Rappel de remboursement", msg, pd.to_datetime(rr["due_date"]).date(), True)
                                st.success("WhatsApp est prêt avec le message rempli. Cliquez sur le bouton ci-dessous pour l'envoyer.")
                                st.link_button("💬 Ouvrir WhatsApp et envoyer", wa["url"], use_container_width=True)
                            except Exception as exc:
                                st.error(str(exc))
                    with c2:
                        if st.button("👤 Espace membre", key="space_loan"):
                            create_member_reminder(member_id, "remboursement", "Rappel de remboursement", msg, pd.to_datetime(rr["due_date"]).date(), False)
                            st.success("Rappel ajouté à l'espace membre.")

        with tab_p:
            default = f"Bonjour {member_row['full_name']},\n\n"
            custom = st.text_area("Votre remarque", value=default, height=200, key="personal_remark")
            st.caption("Le message est entièrement modifiable avant l'envoi.")
            c1, c2 = st.columns(2)
            with c1:
                if st.button("📱 WhatsApp avec cette remarque", key="wa_remark"):
                    try:
                        wa = send_whatsapp(member_row["phone"], custom)
                        create_member_reminder(member_id, "remarque", "Remarque de l'administration", custom, None, True)
                        st.success("WhatsApp est prêt avec la remarque remplie. Cliquez sur le bouton ci-dessous pour l'envoyer.")
                        st.link_button("💬 Ouvrir WhatsApp et envoyer", wa["url"], use_container_width=True)
                    except Exception as exc:
                        st.error(str(exc))
            with c2:
                if st.button("👤 Publier dans l'espace membre", key="space_remark"):
                    create_member_reminder(member_id, "remarque", "Remarque de l'administration", custom, None, False)
                    st.success("Remarque publiée dans l'espace membre.")


# ============================================================
# RAPPORT GLOBAL
# ============================================================

# ============================================================
# COMMUNICATION ADMIN ↔ MEMBRES
# ============================================================

elif page == "Communication":
    brand_hero("Communication", "Un espace de dialogue entre l'administration et chaque membre.", compact=True)
    ctab1, ctab2 = st.tabs(["📥 Messages reçus", "📨 Écrire à un membre"])

    with ctab1:
        inbox = get_member_messages()
        if inbox.empty:
            st.info("Aucun message ou réclamation.")
        else:
            for _, r in inbox.iterrows():
                sender = r["member_name"] or "Membre"
                kind = "Réclamation" if r["message_type"] == "reclamation" else "Message"
                with st.container(border=True):
                    st.markdown(f"**👤 {sender} — {kind} — {r['subject'] or 'Sans objet'}**")
                    st.write(str(r["message"]))
                    if r.get("attachment_name") and r.get("attachment_data") is not None:
                        _att_data = r.get("attachment_data")
                        if isinstance(_att_data, memoryview):
                            _att_data = _att_data.tobytes()
                        elif not isinstance(_att_data, (bytes, bytearray)):
                            try:
                                _att_data = bytes(_att_data)
                            except Exception:
                                _att_data = None
                        if _att_data:
                            st.download_button(
                                "📎 Télécharger la pièce jointe",
                                data=_att_data,
                                file_name=str(r.get("attachment_name")),
                                mime=str(r.get("attachment_mime") or "application/octet-stream"),
                                key=f"admin_attachment_{int(r['id'])}",
                            )
                    st.caption(f"Reçu le {r['created_at']}")
                    if not bool(r["is_read"]):
                        mark_message_read(r["id"])
                    with st.form(f"reply_form_{int(r['id'])}"):
                        reply = st.text_area("Réponse", height=100, key=f"reply_{int(r['id'])}")
                        reply_attachment = st.file_uploader(
                            "📎 Pièce jointe (photo, PDF ou Word, 10 Mo max)",
                            type=["png", "jpg", "jpeg", "webp", "pdf", "doc", "docx"],
                            key=f"reply_attachment_{int(r['id'])}",
                        )
                        send_reply = st.form_submit_button("📨 Répondre au membre")
                        if send_reply:
                            try:
                                send_admin_message_to_member(
                                    int(r["member_id"]), f"Re: {r['subject'] or 'Message'}", reply,
                                    attachment_name=reply_attachment.name if reply_attachment is not None else None,
                                    attachment_mime=reply_attachment.type if reply_attachment is not None else None,
                                    attachment_data=reply_attachment.getvalue() if reply_attachment is not None else None,
                                )
                                st.success("Réponse envoyée dans l'espace membre.")
                                st.rerun()
                            except Exception as exc:
                                st.error(str(exc))

    with ctab2:
        mdf = get_members(True)
        if mdf.empty:
            st.info("Aucun membre actif.")
        else:
            options = build_member_options(mdf, include_phone=False)
            selected = st.selectbox("Membre destinataire", list(options.keys()), key="communication_member")
            target_id = options[selected]
            with st.form("admin_message_form"):
                subject = st.text_input("Objet")
                message_type = st.selectbox("Type", ["Message", "Réclamation / suivi", "Information"])
                message = st.text_area("Message", height=160)
                attachment = st.file_uploader(
                    "📎 Joindre une photo, un PDF ou un document Word (facultatif, 10 Mo max)",
                    type=["png", "jpg", "jpeg", "webp", "pdf", "doc", "docx"],
                    key="admin_new_message_attachment",
                )
                send = st.form_submit_button("📨 Envoyer dans l'espace membre", type="primary")
                if send:
                    try:
                        send_admin_message_to_member(
                            target_id, subject, message,
                            "reclamation" if message_type == "Réclamation / suivi" else "message",
                            attachment_name=attachment.name if attachment is not None else None,
                            attachment_mime=attachment.type if attachment is not None else None,
                            attachment_data=attachment.getvalue() if attachment is not None else None,
                        )
                        st.success("Message envoyé au membre.")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))


elif page == "Rapport global":

    brand_hero(
        "Rapport global",
        "Une vue complète de toutes les cotisations, tous les emprunts, les remboursements et les échéances.",
        compact=True,
    )

    data = global_report_data()

    st.markdown(
        """<div class="global-report-card">
        <div style="font-size:1.25rem;font-weight:900;">📊 Situation globale</div>
        <div style="margin-top:8px;opacity:.92;line-height:1.55;">
        Le disponible net est calculé selon les opérations enregistrées : <b>cotisations + remboursements reçus − montants empruntés</b>.
        Les données correspondent uniquement aux opérations présentes dans la base.
        </div></div>""",
        unsafe_allow_html=True,
    )

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total cotisé", money(data["total_contributed"]))
    c2.metric("Total emprunté", money(data["total_borrowed"]))
    c3.metric("Somme reçue", money(data["total_received"]))
    c4.metric("Reste à recevoir", money(data["outstanding"]))
    c5.metric("Disponible net", money(data["available"]))

    st.write(f"**Mois de cotisation enregistrés :** {', '.join(data['contribution_months']) if data['contribution_months'] else 'Aucun'}")
    st.write(f"**Membres :** {len(data['members'])}  •  **Échéances :** {len(data['installments'])}")

    st.markdown('<div class="section-title">👥 Synthèse par membre</div>', unsafe_allow_html=True)
    display_summary = data["summary"].copy()
    if not display_summary.empty:
        for col in ["Total cotisé", "Total emprunté", "Somme reçue", "Échéances prévues", "Reste à recevoir", "Disponible net"]:
            display_summary[col] = display_summary[col].map(money)
    st.dataframe(display_summary, use_container_width=True, hide_index=True)

    b1, b2 = st.columns(2)
    with b1:
        st.download_button(
            "📥 Télécharger le rapport global PDF",
            data=generate_global_pdf(),
            file_name=f"rapport_global_epargne_{date.today().isoformat()}.pdf",
            mime="application/pdf",
            use_container_width=True,
            type="primary",
        )
    with b2:
        st.download_button(
            "📊 Télécharger le rapport global Excel",
            data=generate_global_excel(),
            file_name=f"rapport_global_epargne_{date.today().isoformat()}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )

    with st.expander("Voir toutes les cotisations"):
        st.dataframe(data["contributions"], use_container_width=True, hide_index=True)
    with st.expander("Voir tous les emprunts"):
        st.dataframe(data["loans"], use_container_width=True, hide_index=True)
    with st.expander("Voir toutes les échéances"):
        st.dataframe(data["installments"], use_container_width=True, hide_index=True)


# ============================================================
# BULLETINS PDF
# ============================================================

elif page == "Bulletins PDF":

    brand_hero("Bulletins PDF", "Un relevé clair et élégant pour chaque membre.", compact=True)

    df = get_members(False)

    if df.empty:

        st.info(
            "Aucun membre."
        )

    else:

        options = {
            f"{r['full_name']} — {r['phone']}": rid
            for _, r in df.iterrows()
            if (rid := safe_int_id(r.get("id"))) is not None
        }

        option_labels = list(options.keys())
        if not option_labels:
            st.warning("Aucun membre disponible pour générer un bulletin.")
            st.stop()

        selected = st.selectbox(
            "Membre",
            option_labels,
            index=0,
            key="bulletin_member_select"
        )

        member_id = options.get(selected)
        if member_id is None:
            st.warning("Le membre sélectionné n'est plus disponible. Actualisez la page.")
            st.stop()

        pdf = generate_member_pdf(
            member_id
        )

        st.download_button(
            "📥 Télécharger le bulletin PDF",
            data=pdf,
            file_name="bulletin_epargne.pdf",
            mime="application/pdf"
        )


# ============================================================
# ADMINISTRATEURS
# ============================================================


elif page == "Audits":
    audit_admin_action_page()

elif page == "Administrateurs":

    brand_hero("Administrateurs", "Gérez les administrateurs et les comptes personnels des membres.", compact=True)

    tab_admins, tab_members_accounts = st.tabs(["👨‍💼 Administrateurs", "👤 Comptes membres"])

    with tab_admins:
        st.subheader("Ajouter un administrateur")
        with st.form("admin_form"):
            full_name = st.text_input("Nom complet")
            username = st.text_input("Nom d'utilisateur")
            password = st.text_input("Mot de passe", type="password")
            submit = st.form_submit_button("Ajouter")
            if submit:
                try:
                    add_admin(username, password, full_name)
                    st.success("Administrateur ajouté.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Impossible d'ajouter l'administrateur : {exc}")
        st.divider()
        st.dataframe(get_admins(), use_container_width=True, hide_index=True)

    with tab_members_accounts:
        st.subheader("Authentification des membres")
        st.info("Chaque compte est lié à un seul membre. Un membre connecté ne peut voir ni modifier les données des autres membres.")
        members_df = get_members(False)
        if members_df.empty:
            st.warning("Ajoutez d'abord un membre dans le menu Membres.")
        else:
            member_options = build_member_options(members_df, include_phone=False)
            if not member_options:
                st.info("Aucun membre avec un nom et un identifiant valides. Ajoutez d'abord un membre.")
                st.stop()
            selected_label = st.selectbox(
                "Membre à authentifier",
                list(member_options.keys()),
                key="admin_member_account_select"
            )
            selected_member_id = member_options.get(selected_label)
            if selected_member_id is None:
                st.warning("Le membre sélectionné n'est plus disponible. Actualisez la page.")
                st.stop()
            current = members_df[members_df["id"] == selected_member_id].iloc[0]
            with st.form("member_account_form"):
                member_login = st.text_input("Identifiant membre", value=str(current.get("member_username") or ""), placeholder="ex. issa.membre")
                member_pass = st.text_input("Mot de passe membre", type="password", placeholder="Nouveau mot de passe")
                member_active = st.checkbox("Autoriser la connexion", value=bool(current.get("member_login_active") or False))
                save_member_login = st.form_submit_button("💾 Enregistrer le compte membre", type="primary")
                if save_member_login:
                    try:
                        set_member_login(selected_member_id, member_login, member_pass, member_active)
                        st.success("Compte membre enregistré. Le membre peut maintenant se connecter depuis l'onglet Membre de la page d'accueil.")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))

            st.markdown("### État des comptes membres")
            status_df = get_member_login_status().copy()
            status_df["État"] = status_df["member_login_active"].map(lambda x: "Actif" if bool(x) else "Désactivé")
            status_df = status_df.rename(columns={"full_name": "Membre", "member_username": "Identifiant"})
            status_df = status_df[["id", "Membre", "phone", "Identifiant", "État"]]
            status_df = status_df.rename(columns={"id": "ID", "phone": "Téléphone"})
            st.dataframe(status_df, use_container_width=True, hide_index=True)

            st.divider()
            st.subheader("🆘 Demandes d'accès oublié")
            st.caption("Un membre qui ne peut plus se connecter peut signaler son oubli depuis la page d'accueil. Après vérification de son identité, vous pouvez définir ici un nouvel identifiant et un nouveau mot de passe.")
            pending_requests = get_member_access_requests(pending_only=True)
            if pending_requests.empty:
                st.success("Aucune demande d'accès en attente.")
            else:
                st.dataframe(
                    pending_requests[["id", "member_name", "submitted_phone", "submitted_username", "reason", "created_at"]].rename(columns={
                        "id": "ID", "member_name": "Membre", "submitted_phone": "Téléphone fourni",
                        "submitted_username": "Ancien identifiant", "reason": "Message", "created_at": "Date"
                    }),
                    use_container_width=True, hide_index=True
                )
                request_options = {
                    f"#{safe_int_id(r['id'])} — {r['member_name']} — {r['created_at']}": safe_int_id(r['id'])
                    for _, r in pending_requests.iterrows() if safe_int_id(r.get('id')) is not None
                }
                if request_options:
                    selected_request_label = st.selectbox("Demande à traiter", list(request_options.keys()), key="member_access_request_select")
                    selected_request_id = request_options[selected_request_label]
                    req_row = pending_requests[pending_requests["id"].map(safe_int_id) == selected_request_id].iloc[0]
                    linked_member_id = safe_int_id(req_row.get("member_id"))
                    if linked_member_id is None:
                        st.warning("La demande n'a pas été automatiquement reliée à un membre. Sélectionnez le membre après vérification de son identité.")
                        member_reset_options = build_member_options(members_df, include_phone=False)
                        reset_selected_label = st.selectbox("Membre vérifié", list(member_reset_options.keys()), key="recovery_member_select")
                        linked_member_id = member_reset_options.get(reset_selected_label)
                    else:
                        linked_row = members_df[members_df["id"] == linked_member_id]
                        linked_name = str(linked_row.iloc[0]["full_name"]) if not linked_row.empty else str(req_row.get("member_name") or "")
                        st.info(f"Membre identifié : **{linked_name}**")
                    with st.form("member_access_reset_form"):
                        reset_username = st.text_input("Nouvel identifiant", placeholder="Ex. prenom.nom")
                        reset_password = st.text_input("Nouveau mot de passe", type="password")
                        reset_password_confirm = st.text_input("Confirmer le mot de passe", type="password")
                        reset_note = st.text_area("Note de résolution (facultatif)", placeholder="Ex. Identité vérifiée par téléphone.")
                        resolve_request = st.form_submit_button("🔑 Définir le nouvel accès et clôturer la demande", type="primary")
                        if resolve_request:
                            if reset_password != reset_password_confirm:
                                st.error("Les deux mots de passe ne correspondent pas.")
                            elif linked_member_id is None:
                                st.error("Sélectionnez un membre vérifié avant de poursuivre.")
                            else:
                                try:
                                    resolve_member_access_request(selected_request_id, linked_member_id, reset_username, reset_password, reset_note)
                                    st.success("Nouveaux identifiants enregistrés et demande clôturée. Le membre pourra se reconnecter avec cet accès.")
                                    st.rerun()
                                except Exception as exc:
                                    st.error(str(exc))
