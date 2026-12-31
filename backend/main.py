import io
import os
import uuid
import json
import httpx
import jwt
import re
import hmac
import hashlib
import boto3
from botocore.client import Config
from botocore.exceptions import ClientError
import time
from datetime import datetime, timedelta
from typing import List, Optional
from urllib.parse import quote, urlparse
from fastapi import FastAPI, Depends, HTTPException, Request, Response, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.security import OAuth2PasswordBearer
from fastapi.responses import StreamingResponse
from collections import defaultdict
import mimetypes
from sqlalchemy import update
from sqlalchemy import or_, and_, func
from sqlalchemy.orm import Session, sessionmaker
import requests
from icalendar import Calendar
import pytz
from contextlib import asynccontextmanager
from dotenv import load_dotenv
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import asyncio
import pdfplumber

from models import (
    Base,
    DBAssignment,
    DBAttachment,
    DBAttachmentLike,
    DBAuditLog,
    DBChangelog,
    DBCourse,
    DBSemester,
    DBHiddenMoodleUID,
    DBSummary,
    DBSummaryLike,
    DBUser,
    DBUserAssignment,
    DBUserCourse,
    DBUserStat,
    DBUserGrade,
    DBStudyCourse,
    DBStudyTopic,
    DBStudySession,
    SessionLocal,
    engine,
)
from schemas import (
    AdvanceSemesterPayload,
    AssignmentCreate,
    AttachmentUpdate,
    ChangelogFeature,
    ChangelogPayload,
    CourseCodeUpdate,
    CourseUpdate,
    GradeCreate,
    GradeUpdate,
    MergeAssignmentsRequest,
    MoodleSyncRequest,
    ProgressUpdateReq,
    SemesterOut,
    UpdateVersionRequest,
    RoleUpdate,
    StudyCourseCreate,
    StudyCourseUpdate,
    StudyTopicCreate,
    StudyTopicToggle,
    StudySessionCreate
)

# Load environment variables from .env file
load_dotenv()

# --- Configuration & Environment ---
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "https://api.myteaspoon.tech/api/v2/auth/callback")
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://myteaspoon.tech")
JWT_SECRET = os.getenv("JWT_SECRET")
APP_SECRET = os.getenv("SECRET_KEY").encode()
if not JWT_SECRET or not APP_SECRET:
    raise RuntimeError("JWT_SECRET and APP_SECRET must be set in the environment")

# --- MinIO Configuration ---
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "http://minio:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY")
MINIO_PUBLIC_URL = os.getenv("MINIO_PUBLIC_URL", "https://api.myteaspoon.tech")
BUCKET_NAME = "teaspoon-files"
SUMMARIES_BUCKET = "teaspoon-summaries"

s3_client = boto3.client(
    's3',
    endpoint_url=MINIO_ENDPOINT,
    aws_access_key_id=MINIO_ACCESS_KEY,
    aws_secret_access_key=MINIO_SECRET_KEY,
    config=Config(signature_version='s3v4')
)

# Ensure both buckets exist on startup
for bucket in [BUCKET_NAME, SUMMARIES_BUCKET]:
    try:
        s3_client.head_bucket(Bucket=bucket)
    except ClientError:
        try:
            s3_client.create_bucket(Bucket=bucket)
        except Exception as e:
            print(f"Warning: Could not create MinIO bucket {bucket} on startup. ({e})")

# --- App Setup ---
scheduler = AsyncIOScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- STARTUP LOGIC ---
    scheduler.add_job(async_nightly_job, CronTrigger(hour=2, minute=0))
    scheduler.start()
    print("Nightly Moodle Sync Scheduler Started!")

    yield  # Yield control back to FastAPI to run the server

    # --- SHUTDOWN LOGIC ---
    print("Shutting down Moodle Sync Scheduler...")
    scheduler.shutdown()
app = FastAPI(title="Teaspoon API", lifespan=lifespan,
              docs_url="/docs" if os.getenv("ENABLE_API_DOCS") == "1" else None,
              redoc_url=None, openapi_url="/openapi.json" if os.getenv("ENABLE_API_DOCS") == "1" else None)

# Robust CORS handling with regex catch-all
allowed_origins = ["https://myteaspoon.tech", "https://dev.myteaspoon.tech"]
if FRONTEND_URL and FRONTEND_URL not in allowed_origins:
    allowed_origins.append(FRONTEND_URL.strip().rstrip("/"))

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


# Anti-Cache Middleware to prevent browsers from holding onto ghost 200 OK errors
@app.middleware("http")
async def prevent_browser_caching(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def touch_course_vitality(db: Session, course_code: str):
    """Updates the last_edited timestamp for a course to keep it active."""
    # Don't track the personal 'My Tasks' pseudo-course
    if course_code == "9990999":
        return

    course = db.query(DBCourse).filter(DBCourse.code == course_code).first()
    if course:
        course.last_edited = datetime.utcnow()
        db.add(course)


# --- Authentication Dependencies ---
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token", auto_error=False)


# --- Helper Functions ---
def _user_from_token(token, db):
    payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    if payload.get("scope"):  # scoped tokens (e.g. calendar feed) are not auth tokens
        raise ValueError("scoped token")
    user = db.query(DBUser).filter(DBUser.id == payload.get("id")).first()
    if not user:
        raise ValueError("user no longer exists")
    payload["role"] = user.role  # role from DB, not the (possibly stale) token
    return payload


def get_optional_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    if not token:
        return None
    try:
        return _user_from_token(token, db)
    except Exception:
        return None


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        return _user_from_token(token, db)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")


def get_active_semester_code(db: Session) -> str:
    """Fetches the code of the currently active semester (position 0)."""
    active_sem = db.query(DBSemester).filter(DBSemester.position == 0).first()
    return active_sem.code if active_sem else None


def get_admin_user(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    if not user or user.role not in ["admin", "owner"]:
        raise HTTPException(status_code=403, detail="Admin access strictly required")
    return user


def get_write_user(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    if user and user.role == "restricted":
        raise HTTPException(status_code=403, detail="Your account has been restricted from making edits.")
    return current_user  # Returns the normal payload so your routes don't break


# --- Study tab gate ---
# The Study tab is owner-only for now. To open it to all users later,
# flip this single constant to False (frontend tab visibility mirrors it
# in StudyTab/App via the owner role check).
STUDY_TAB_OWNER_ONLY = True


def get_study_user(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Gate for every /study endpoint. Role is read from the DB (via
    _user_from_token), never trusted from the token alone."""
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    if not user:
        raise HTTPException(status_code=403, detail="Study tab is not available for this account.")
    if STUDY_TAB_OWNER_ONLY and user.role != "owner":
        raise HTTPException(status_code=403, detail="Study tab is not available for this account.")
    if user.role == "restricted":
        raise HTTPException(status_code=403, detail="Your account has been restricted from making edits.")
    return current_user


# --- Grades Helper Functions ---
def ensure_course_exists(db: Session, code: str, name: str):
    existing = db.query(DBCourse).filter(DBCourse.code == code).first()
    if not existing:
        new_course = DBCourse(code=code, name=name)
        db.add(new_course)
        db.commit()


def recalculate_user_gpa(user_id: int, db: Session):
    """Helper function to recalculate the user's running totals based on actual rows"""
    user = db.query(DBUser).filter(DBUser.id == user_id).first()
    grades = db.query(DBUserGrade).filter(DBUserGrade.user_id == user_id).all()
    
    t_credits, w_sum, b_credits = 0.0, 0.0, 0.0
    
    for g in grades:
        if g.is_pass_fail:
            b_credits += g.credits
        else:
            t_credits += g.credits
            w_sum += ((g.score or 0) * g.credits)
            
    user.total_credits = t_credits
    user.weighted_sum = w_sum
    user.binary_credits = b_credits
    db.commit()
    db.refresh(user)
    return user


# MinIO helper functions
def generate_secure_download_query(resource_id: int, kind: str = "attachment", expires_in_seconds: int = 3600) -> str:
    """Signed download query; kind is part of the signed message so an
    attachment signature can never be replayed against a summary (or v.v.)."""
    expires_at = int(time.time()) + expires_in_seconds
    message = f"{kind}:{resource_id}:{expires_at}".encode()
    signature = hmac.new(APP_SECRET, message, hashlib.sha256).hexdigest()
    return f"?expires={expires_at}&sig={signature}"


def verify_download_signature(kind: str, resource_id: int, expires: int, sig: str):
    if int(time.time()) > expires:
        raise HTTPException(status_code=403, detail="Download link has expired. Please refresh the page.")
    expected = hmac.new(APP_SECRET, f"{kind}:{resource_id}:{expires}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=403, detail="Invalid or tampered download signature.")


# Upload safety: allowlist types, cap size, serve inline only for safe types.
ALLOWED_UPLOAD_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".txt", ".md",
                       ".zip", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                       ".csv", ".py", ".c", ".cpp", ".h", ".java", ".ipynb"}
INLINE_SAFE_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp"}
MAX_UPLOAD_BYTES = 25 * 1024 * 1024


def validate_upload(file: UploadFile) -> str:
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_UPLOAD_EXTS:
        raise HTTPException(status_code=400, detail=f"File type {ext or '(none)'} is not allowed")
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File is larger than 25 MB")
    return ext


def safe_download_headers(filename: str) -> dict:
    ext = os.path.splitext(filename or "")[1].lower()
    disposition = "inline" if ext in INLINE_SAFE_EXTS else "attachment"
    return {
        "Content-Disposition": f"{disposition}; filename*=utf-8''{quote(filename)}",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }


def ensure_assignment_visible(assignment, user_id):
    """Private (9990999) tasks are invisible to everyone but their owner."""
    if assignment.course_code == "9990999" and assignment.user_id != user_id:
        raise HTTPException(status_code=404, detail="Assignment not found")


def file_stream(response):
    """Yields large files from S3 in 1MB chunks to prevent memory overload"""
    for chunk in response['Body'].iter_chunks(chunk_size=1024 * 1024):
        if chunk:
            yield chunk



# --- Moodle ICS fetch diagnostics ---
# The Moodle export URL carries an authtoken, so never log the query string.
class MoodleFetchError(Exception):
    """Moodle could not be fetched, or returned something that is not an ICS feed."""

    def __init__(self, kind, detail, status_code=None):
        super().__init__(detail)
        self.kind = kind
        self.detail = detail
        self.status_code = status_code


class MoodleParseError(Exception):
    """Moodle returned an ICS-looking body that icalendar could not parse."""


def _moodle_url_label(ics_url: str) -> str:
    """scheme://host/path only -- the query string holds the authtoken."""
    parsed = urlparse(ics_url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _classify_moodle_body(content: bytes) -> str:
    head = content[:512].decode("utf-8", errors="ignore").strip().lower()
    if not head:
        return "empty"
    if head.startswith("begin:vcalendar"):
        return "ical"
    if "invalid authentication" in head:
        return "invalid_auth"
    if head.startswith("<!doctype") or head.startswith("<html") or "<html" in head:
        return "html"
    return "other"



# --- Moodle link storage encryption ---
# The export URL contains an authtoken (a bearer credential for the user's
# calendar), so it is encrypted at rest with Fernet. The key lives only in
# the MOODLE_LINK_ENCRYPTION_KEY env var, never in the DB or repo:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Legacy plaintext rows still decrypt (returned as-is) and are re-encrypted
# on next save / nightly sync.
_MOODLE_LINK_PREFIX = "enc:v1:"


def _moodle_link_fernet():
    key = os.getenv("MOODLE_LINK_ENCRYPTION_KEY")
    if not key:
        return None
    from cryptography.fernet import Fernet
    return Fernet(key.encode())


def encrypt_moodle_link(ics_url: str) -> str:
    fernet = _moodle_link_fernet()
    if fernet is None:
        raise RuntimeError(
            "MOODLE_LINK_ENCRYPTION_KEY is not configured; refusing to store "
            "a Moodle calendar link (authtoken) in plaintext"
        )
    return _MOODLE_LINK_PREFIX + fernet.encrypt(ics_url.encode()).decode()


def decrypt_moodle_link(stored):
    if not stored:
        return stored
    if not stored.startswith(_MOODLE_LINK_PREFIX):
        return stored  # legacy plaintext row
    fernet = _moodle_link_fernet()
    if fernet is None:
        raise RuntimeError("MOODLE_LINK_ENCRYPTION_KEY is not configured; cannot decrypt stored Moodle link")
    return fernet.decrypt(stored[len(_MOODLE_LINK_PREFIX):].encode()).decode()


def mask_moodle_link(stored):
    """What the frontend may see: that a link exists, never the token."""
    if not stored:
        return None
    try:
        return _moodle_url_label(decrypt_moodle_link(stored)) + "?…"
    except Exception:
        return "saved link (unreadable)"


def fetch_moodle_ics(ics_url: str) -> bytes:
    """Fetch a Moodle calendar export, logging enough to tell apart the
    failure modes that used to collapse into one generic 500:
    WAF/IP block (403 or HTML block page), timeout/connection failure
    (network path from this host), and a stale authtoken
    (200 + 'Invalid authentication')."""
    label = _moodle_url_label(ics_url)
    started = time.monotonic()
    try:
        response = requests.get(
            ics_url,
            timeout=(5, 20), allow_redirects=False,
            headers={
                "User-Agent": "Teaspoon/1.0 (Moodle calendar sync)",
                "Accept": "text/calendar, text/plain;q=0.9, */*;q=0.5",
            },
        )
    except requests.Timeout as e:
        print(f"MOODLE FETCH timeout url={label} error={type(e).__name__}: {e}")
        raise MoodleFetchError("timeout", f"Moodle did not respond in time ({label})") from e
    except requests.ConnectionError as e:
        print(f"MOODLE FETCH connection_error url={label} error={type(e).__name__}: {e}")
        raise MoodleFetchError("connection_error", f"Could not connect to Moodle ({label})") from e
    except requests.RequestException as e:
        print(f"MOODLE FETCH request_error url={label} error={type(e).__name__}: {e}")
        raise MoodleFetchError("request_error", f"Moodle request failed ({label}): {e}") from e

    elapsed_ms = int((time.monotonic() - started) * 1000)
    body_kind = _classify_moodle_body(response.content)
    print(
        f"MOODLE FETCH url={label} status={response.status_code} "
        f"content_type={response.headers.get('Content-Type', '-')!r} "
        f"server={response.headers.get('Server', '-')!r} "
        f"bytes={len(response.content)} body={body_kind} elapsed_ms={elapsed_ms} "
        f"final_url={_moodle_url_label(response.url)}"
    )

    if response.status_code != 200:
        raise MoodleFetchError(
            "http_status",
            f"Moodle returned HTTP {response.status_code} (body={body_kind}); "
            "a 403 here usually means the request was blocked before reaching Moodle",
            status_code=response.status_code,
        )
    if body_kind == "invalid_auth":
        raise MoodleFetchError(
            "invalid_auth",
            "Moodle rejected the calendar link's authtoken; generate a fresh export URL in Moodle",
            status_code=response.status_code,
        )
    if body_kind != "ical":
        raise MoodleFetchError(
            "unexpected_body",
            f"Moodle returned HTTP 200 but the body is {body_kind}, not an ICS feed "
            "(an HTML body usually means a block/login page, not Moodle itself)",
            status_code=response.status_code,
        )
    return response.content

# Moodle import helper functions
def process_moodle_link(ics_url: str, user_id: int, db: Session):
    """Core logic to fetch, parse, and upsert Moodle assignments."""
    active_semester_code = get_active_semester_code(db)

    # Only fetch Technion Moodle calendar exports. A host/year mismatch is
    # logged, not punished: the old code silently deleted the user's saved
    # link and reported success with 0 synced, which looked exactly like a
    # fetch failure from the outside.
    parsed_url = urlparse(ics_url)
    if parsed_url.scheme != "https" or not re.fullmatch(
        r"moodle\d+\.technion\.ac\.il", parsed_url.netloc
    ):
        print(f"MOODLE FETCH invalid_url url={_moodle_url_label(ics_url)}")
        raise MoodleFetchError(
            "invalid_url",
            "Expected a https://moodleNN.technion.ac.il calendar export URL",
        )
    if active_semester_code:
        semester_year = active_semester_code.split('_')[0]
        if len(semester_year) == 4 and semester_year.isdigit():
            expected_host = f"moodle{int(semester_year[-2:]) - 1}.technion.ac.il"
            if parsed_url.netloc != expected_host:
                print(
                    f"MOODLE FETCH host_mismatch expected={expected_host} "
                    f"got={parsed_url.netloc} active_semester={active_semester_code} "
                    "(fetching anyway)"
                )

    ics_content = fetch_moodle_ics(ics_url)
    return process_moodle_ics(ics_content, user_id, db, source=_moodle_url_label(ics_url))


def process_moodle_ics(ics_content: bytes, user_id: int, db: Session, source: str = "upload"):
    """Parse an ICS feed (fetched or uploaded) and upsert its assignments."""
    active_semester_code = get_active_semester_code(db)
    try:
        cal = Calendar.from_ical(ics_content)
    except Exception as e:
        print(f"MOODLE PARSE error source={source} error={type(e).__name__}: {e}")
        raise MoodleParseError(f"Could not parse Moodle calendar: {e}") from e
    sync_count = 0
    
    hidden_records = db.query(DBHiddenMoodleUID.moodle_uid).all()
    blacklisted_uids = {record[0] for record in hidden_records} # Fast lookup set

    for component in cal.walk():
        if component.name == "VEVENT":
            summary = str(component.get('summary', '')).strip()
            deadline_keywords = ['הגשה', 'הגשת', 'להגיש', 'גליון', 'גיליון', 'תרגיל', 'נסגר', 'is due', 'Quiz', 'סימולציה']

            moodle_uid = str(component.get('uid', ''))
            if moodle_uid in blacklisted_uids: continue

            # Filter out Zoom meetings or course openings
            if summary.startswith("נפתח ב") or "קישור" in summary or "זום" in summary or "סקר" in summary or "מילואים" in summary:
                continue

            if not any(word in summary for word in deadline_keywords):
                continue

            # Extract Deadline
            dt_field = component.get('dtend') or component.get('dtstart')
            if not dt_field: continue

            deadline = dt_field.dt
            if not isinstance(deadline, datetime):
                deadline = datetime.combine(deadline, datetime.max.time())
            if deadline.tzinfo:
                deadline = deadline.astimezone(pytz.utc).replace(tzinfo=None)

            # Skip past deadlines
            if deadline < datetime.utcnow():
                continue

            # Extract Category (Technion Moodle Format)
            category_prop = component.get('categories')
            if not category_prop:
                continue

            # Properly extract the raw text from the icalendar vCategory object
            try:
                category_str = category_prop.to_ical().decode('utf-8')
            except AttributeError:
                category_str = str(category_prop)

            raw_code = category_str.split('.')[0]  # e.g. '00440252'

            course_code = raw_code.lstrip('0')
            course_code = course_code.zfill(7)

            moodle_uid = str(component.get('uid', ''))
            if not moodle_uid: continue

            clean_title = (summary.replace(" נסגרת", "").replace(" נסגר", "")
                           .replace(" is due", "").replace("הגשת ", "").replace("הגשה ", "")
                           .replace("יש להגיש", "").replace(" את ", "").replace("תאריך ", "").strip())

            # Regex to extract structured assignment names
            pattern = r"(תרגיל|סימולציה|גיליון|גליון|Quiz|HW|WW).*?(\d+)"
            match = re.search(pattern, clean_title, re.IGNORECASE)

            if match:
                keyword = match.group(1)

                # Optional: Standardize spelling (make "גליון" -> "גיליון" and capitalize English words)
                if keyword == "גליון":
                    keyword = "גיליון"
                elif keyword.lower() == "quiz":
                    keyword = "Quiz"
                elif keyword.lower() == "ww":
                    keyword = "WW"

                number = match.group(2)
                clean_title = f"{keyword} {number}"

            # Deduplication: Check if it exists by UID or (Code + Title)
            existing = db.query(DBAssignment).filter(DBAssignment.moodle_uid == moodle_uid).first()

            if not existing:
                # 2. Heuristic Search: Find manual assignments in the same course (no moodle_uid yet)
                manual_candidates = db.query(DBAssignment).filter(
                    DBAssignment.course_code == course_code,
                    DBAssignment.moodle_uid == None
                ).all()

                for cand in manual_candidates:
                    # Safely convert the database string back to a datetime object
                    cand_deadline_dt = cand.deadline
                    if isinstance(cand_deadline_dt, str):
                        # Standardize "YYYY-MM-DD HH:MM:SS" SQLite format
                        clean_str = cand_deadline_dt[:19].replace('T', ' ')
                        try:
                            cand_deadline_dt = datetime.strptime(clean_str, "%Y-%m-%d %H:%M:%S")
                        except ValueError:
                            continue  # Skip if unparseable

                    # Now we can safely subtract them!
                    delta_days = abs((cand_deadline_dt - deadline).days)

                    if delta_days <= 10:
                        # Extract the first number found in both titles
                        cand_num_match = re.search(r"(\d+)", str(cand.title))
                        new_num_match = re.search(r"(\d+)", clean_title)

                        if (not new_num_match or (
                                cand_num_match and new_num_match and cand_num_match.group(1) == new_num_match.group(
                                1))):
                            existing = cand
                            print(f"DEBUG [AUTO-MERGE]: Merged Moodle '{clean_title}' into Manual '{cand.title}'")
                            break

            if existing:
                if not existing.moodle_uid: existing.moodle_uid = moodle_uid

                # Check for deadline updates (Convert both to strings to compare safely)
                existing_deadline_str = str(existing.deadline)[:19].replace('T', ' ')
                new_deadline_str = str(deadline)[:19]

                if existing_deadline_str != new_deadline_str:
                    existing.deadline = deadline
                    sync_count += 1

                if getattr(existing, 'course_code', existing.course_code) != course_code:
                    if hasattr(existing, 'course_code'):
                        existing.course_code = course_code
                    else:
                        existing.course_code = course_code
            else:
                print(f"DEBUG [NEW]: {course_code} | '{clean_title}' | Deadline: {deadline}")
                new_assignment = DBAssignment(
                    title=clean_title,
                    course_code=course_code,
                    deadline=deadline,
                    type="Assignment",
                    user_id=user_id,
                    moodle_uid=moodle_uid,
                    semester_code=active_semester_code
                )
                db.add(new_assignment)
                sync_count += 1

    db.commit()
    return sync_count

def run_nightly_moodle_sync():
    print("Starting Smart Nightly Moodle Sync...")
    db = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    try:
        users_with_links = db.query(DBUser).filter(DBUser.moodle_ics_url != None).all()
        user_coverage = {}
        all_uncovered_courses = set()

        for u in users_with_links:
            if not u.moodle_ics_url:
                continue
            try:
                plain_url = decrypt_moodle_link(u.moodle_ics_url)
            except Exception as e:
                print(f"Nightly Moodle Sync: cannot decrypt link for user_id={u.id}: {e}")
                continue
            if not u.moodle_ics_url.startswith(_MOODLE_LINK_PREFIX) and _moodle_link_fernet() is not None:
                u.moodle_ics_url = encrypt_moodle_link(plain_url)  # migrate legacy plaintext
                db.commit()
            user_courses = set(json.loads(u.courses)) if u.courses else set()
            if user_courses:
                user_coverage[u.id] = {"url": plain_url, "courses": user_courses}
                all_uncovered_courses.update(user_courses)

        selected_links = []

        # Greedy algorithm: Pick links that cover the most missing courses
        while all_uncovered_courses:
            best_user_id, max_coverage = None, 0
            for uid, data in user_coverage.items():
                coverage_count = len(data["courses"].intersection(all_uncovered_courses))
                if coverage_count > max_coverage:
                    max_coverage = coverage_count
                    best_user_id = uid

            if not best_user_id: break

            winner_data = user_coverage.pop(best_user_id)
            selected_links.append((best_user_id, winner_data["url"]))
            all_uncovered_courses -= winner_data["courses"]

        # Execute sequentially
        for uid, url in selected_links:
            try:
                process_moodle_link(url, uid, db)
            except Exception as e:
                kind = getattr(e, "kind", type(e).__name__)
                print(f"Nightly Moodle Sync failed user_id={uid} kind={kind}: {e}")
                db.rollback()
            time.sleep(5)  # Polite delay for Moodle servers

    finally:
        db.close()
        print("Nightly sync finished.")


async def async_nightly_job():
    await asyncio.to_thread(run_nightly_moodle_sync)


# Hebrew helper function
def reverse_hebrew(text):
    text = text[::-1]
    # Swap parentheses back to correct orientation
    return text.replace('(', 'TEMP_PAREN').replace(')', '(').replace('TEMP_PAREN', ')')


# --- Auth Routes ---
@app.get("/api/v2/auth/login")
def login_via_google():
    nonce = uuid.uuid4().hex
    ts = int(time.time())
    sig = hmac.new(APP_SECRET, f"oauth:{nonce}:{ts}".encode(), hashlib.sha256).hexdigest()
    state = f"{nonce}.{ts}.{sig}"
    google_auth_url = (f"https://accounts.google.com/o/oauth2/v2/auth?client_id={GOOGLE_CLIENT_ID}"
                       f"&response_type=code&redirect_uri={GOOGLE_REDIRECT_URI}"
                       f"&scope=openid%20email%20profile&state={state}")
    return RedirectResponse(url=google_auth_url)


@app.get("/api/v2/auth/callback")
async def google_auth_callback(code: str, state: str = "", db: Session = Depends(get_db)):
    try:
        nonce, ts, sig = state.split(".")
        expected = hmac.new(APP_SECRET, f"oauth:{nonce}:{ts}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected) or int(time.time()) - int(ts) > 600:
            raise ValueError("bad state")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")
    async with httpx.AsyncClient() as client:
        token_res = await client.post("https://oauth2.googleapis.com/token", data={
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": GOOGLE_REDIRECT_URI
        })
        token_data = token_res.json()
        if "access_token" not in token_data:
            print(f"Google OAuth error: {token_data.get('error')}")
            raise HTTPException(status_code=400, detail="Google sign-in failed")

        user_res = await client.get("https://www.googleapis.com/oauth2/v2/userinfo",
                                    headers={"Authorization": f"Bearer {token_data['access_token']}"})
        user_info = user_res.json()

    user = db.query(DBUser).filter(DBUser.google_id == user_info["id"]).first()
    if not user:
        user = DBUser(google_id=user_info["id"], email=user_info["email"], name=user_info["name"],
                      picture=user_info.get("picture", ""))
        db.add(user)
    else:
        # refresh profile data on every login
        new_picture = user_info.get("picture", "")
        new_name = user_info.get("name", user.name)

        # Only trigger a database update if something actually changed
        if user.picture != new_picture or user.name != new_name:
            user.picture = new_picture
            user.name = new_name

    # Commit changes (either the new user insertion or the updated profile)
    db.commit()
    db.refresh(user)

    jwt_token = jwt.encode({"sub": user.google_id, "id": user.id, "role": user.role, "exp": datetime.utcnow() + timedelta(days=30)},
                           JWT_SECRET, algorithm="HS256")
    return RedirectResponse(url=f"{FRONTEND_URL}/?token={jwt_token}")


@app.get("/api/v2/users/me")
def get_me(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    
    # Calculate ALL likes across all semesters (No semester_code filter)
    total_attach_likes = db.query(DBAttachmentLike).join(
        DBAttachment, DBAttachmentLike.attachment_id == DBAttachment.id
    ).filter(DBAttachment.user_id == user.id).count()

    total_summary_likes = db.query(DBSummaryLike).join(
        DBSummary, DBSummaryLike.summary_id == DBSummary.id
    ).filter(DBSummary.uploader_id == user.id).count()

    # Add any manual vault points
    stats = db.query(DBUserStat).filter(DBUserStat.user_id == user.id).first()
    vault_likes = stats.lifetime_likes if stats else 0

    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "picture": user.picture,
        "role": user.role,
        "totalLikesReceived": total_attach_likes + total_summary_likes + vault_likes,
        "last_seen_version": user.last_seen_version or 0,
        "moodle_ics_url": mask_moodle_link(user.moodle_ics_url),
        "has_moodle_link": bool(user.moodle_ics_url),
        "total_credits": getattr(user, 'total_credits', 0.0),
        "weighted_sum": getattr(user, 'weighted_sum', 0.0),
        "previous_total_credits": getattr(user, 'previous_total_credits', 0.0),
        "previous_weighted_sum": getattr(user, 'previous_weighted_sum', 0.0),
        "binary_credits": getattr(user, 'binary_credits', 0.0),
        "previous_binary_credits": getattr(user, 'previous_binary_credits', 0.0)
    }


# --- Course Routes ---
@app.get("/api/v2/courses")
def get_all_courses(db: Session = Depends(get_db)):
    courses = db.query(DBCourse).all()
    return {
        c.code: {
            "name": c.name,
            "hw_weight": c.hw_weight,
            "hw_keep": c.hw_keep,
            "ww_weight": c.ww_weight,
            "ww_keep": c.ww_keep,
            "exam_weight": c.exam_weight,
            "hw_magen": c.hw_magen,
            "ww_magen": c.ww_magen,
            "exam_magen": c.exam_magen,
            "lab_report_weight": c.lab_report_weight,
            "lab_report_keep": c.lab_report_keep,
            "lab_report_magen": c.lab_report_magen
        } for c in courses
    }


@app.put("/api/v2/courses/{course_code}")
def update_course(course_code: str, course_data: dict, current_user: dict = Depends(get_write_user),
                  db: Session = Depends(get_db)):
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    course = db.query(DBCourse).filter(DBCourse.code == course_code).first()
    is_trusted = user.role in ["admin", "owner"]

    # Filter frontend keys to match EXACTLY what exists in the database
    COURSE_EDITABLE_FIELDS = {"name", "hw_weight", "hw_keep", "ww_weight", "exam_weight",
                              "exam_keep", "credits", "semester_code", "description"}
    valid_data = {k: v for k, v in course_data.items() if k in COURSE_EDITABLE_FIELDS}

    if not course:
        new_course = DBCourse(code=course_code, **valid_data)
        db.add(new_course)
        if not is_trusted:
            audit_log = DBAuditLog(
                user_id=user.id,
                action="CREATE",
                entity_type="COURSE",
                entity_id=course_code,
                new_data=json.dumps(valid_data),
                status="PENDING"
            )
            db.add(audit_log)
    else:
        # Snapshot existing courses before updating safely
        old_data = {key: getattr(course, key) for key in valid_data.keys()}

        for key, value in valid_data.items():
            setattr(course, key, value)

        if not is_trusted:
            audit_log = DBAuditLog(
                user_id=user.id,
                action="UPDATE",
                entity_type="COURSE",
                entity_id=course_code,
                old_data=json.dumps(old_data),
                new_data=json.dumps(valid_data),
                status="PENDING"
            )
            db.add(audit_log)

    touch_course_vitality(db, course_code)

    db.commit()
    return {"success": True}


@app.put("/api/v2/admin/courses/{old_code}/code")
def update_course_code(old_code: str, payload: CourseCodeUpdate, admin: DBUser = Depends(get_admin_user),
                       db: Session = Depends(get_db)):
    new_code = payload.new_code
    if new_code == old_code:
        return {"success": True}

    course = db.query(DBCourse).filter(DBCourse.code == old_code).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    if db.query(DBCourse).filter(DBCourse.code == new_code).first():
        raise HTTPException(status_code=400, detail="Target course code already exists")

    # Clone the course FIRST so the new Foreign Key target exists
    course_dict = {c.name: getattr(course, c.name) for c in course.__table__.columns if c.name != "code"}
    course_dict["code"] = new_code

    new_course = DBCourse(**course_dict)
    db.add(new_course)
    db.flush()  # Pushes the new course to the DB instantly, keeping the transaction open

    # Repoint all assignments to the new course code
    db.query(DBAssignment).filter(DBAssignment.course_code == old_code).update({"course_code": new_code})

    # Safely repoint the many-to-many association table
    db.execute(
        update(DBUserCourse)
        .where(DBUserCourse.course_code == old_code)
        .values(course_code=new_code)
    )

    # Safely destroy the old course now that nothing depends on it
    db.delete(course)

    touch_course_vitality(db, new_code)

    # Commit the entire transaction atomically
    db.commit()

    return {"success": True}


@app.get("/api/v2/users/me/courses")
def get_my_courses(
    semester_code: Optional[str] = None, 
    current_user: dict = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    # Fallback for empty/bad JS strings
    if not semester_code or semester_code in ["undefined", "null", ""]:
        active_sem = db.query(DBSemester).filter(DBSemester.position == 0).first()
        semester_code = active_sem.code if active_sem else None

    # Query the real model directly!
    user_courses_records = db.query(DBUserCourse).filter(
        DBUserCourse.user_id == current_user["id"],
        DBUserCourse.semester_code == semester_code
    ).all()
    
    # Extract just the strings for the frontend
    return [record.course_code for record in user_courses_records]


@app.post("/api/v2/users/me/courses")
def update_my_courses(
    course_codes: List[str], 
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # Get the current active semester
    active_sem = db.query(DBSemester).filter(DBSemester.position == 0).first()
    active_sem_code = active_sem.code if active_sem else None

    if not active_sem_code:
        raise HTTPException(status_code=400, detail="No active semester found")

    # Delete existing selections for THIS SEMESTER ONLY
    db.query(DBUserCourse).filter(
        DBUserCourse.user_id == current_user["id"],
        DBUserCourse.semester_code == active_sem_code
    ).delete(synchronize_session=False)

    # Insert the new selections as real objects
    for code in course_codes:
        new_enrollment = DBUserCourse(
            user_id=current_user["id"],
            course_code=code,
            semester_code=active_sem_code
        )
        db.add(new_enrollment)

    db.commit()
    return {"success": True}


# --- Assignment Routes ---
@app.get("/api/v2/assignments")
def get_assignments(semester_code: Optional[str] = None, optional_user: dict = Depends(get_optional_user), db: Session = Depends(get_db)):
    pending_logs = db.query(DBAuditLog.entity_id).filter(
        DBAuditLog.action == "DELETE",
        DBAuditLog.entity_type == "ASSIGNMENT",
        DBAuditLog.status == "PENDING"
    ).all()

    pending_ids = [int(log[0].split(":")[0]) for log in pending_logs if ":" in log[0]]

    if not semester_code or semester_code in ["undefined", "null", ""]:
        active_sem = db.query(DBSemester).filter(DBSemester.position == 0).first()
        semester_code = active_sem.code if active_sem else None

    conditions = []

    if semester_code:
        conditions.append(DBAssignment.semester_code == semester_code)
    if pending_ids:
        conditions.append(DBAssignment.id.notin_(pending_ids))
    if optional_user:
        current_user_id = optional_user["id"]
        # Users see public courses OR their own private tasks
        user_permission_block = or_(
            DBAssignment.course_code != "9990999",
            and_(
                DBAssignment.course_code == "9990999",
                DBAssignment.user_id == current_user_id
            )
        )
        conditions.append(user_permission_block)

        # FIX 1: If the row exists in the ledger, it is inherently completed
        entries = db.query(DBUserAssignment).filter(DBUserAssignment.user_id == current_user_id).all()
        user_data = {e.assignment_id: {"completed": True, "grade": getattr(e, 'grade', None)} for e in entries}

    else:
        # Guests ONLY see public courses
        conditions.append(DBAssignment.course_code != "9990999")
        user_data = {}

    assignments = db.query(DBAssignment).filter(and_(*conditions)).all()

    print(f"Fetched {len(assignments)} assignments for semester '{semester_code}'")

    results = []
    for a in assignments:
        attachments = []
        for att in a.attachments:
            try:
                # Generate a mathematically un-guessable 1-hour presigned URL
                secure_query = generate_secure_download_query(att.id, kind="attachment", expires_in_seconds=3600)
                url = f"{MINIO_PUBLIC_URL}/api/v2/attachments/{att.id}/download{secure_query}"

                # Dynamically calculate likes and user status
                likes_count = db.query(DBAttachmentLike).filter(DBAttachmentLike.attachment_id == att.id).count()

                is_liked = False
                if optional_user:
                    is_liked = db.query(DBAttachmentLike).filter(
                        DBAttachmentLike.attachment_id == att.id,
                        DBAttachmentLike.user_id == optional_user["id"]
                    ).first() is not None

                attachments.append({
                    "id": att.id,
                    "filename": att.filename,
                    "url": url,
                    "uploader_id": att.user_id,
                    "category": att.category,
                    "likes": likes_count,
                    "isLikedByMe": is_liked
                })
            except Exception as e:
                print(f"Error generating url for {att.filename}: {e}")

        results.append({
            "id": a.id,
            "title": a.title,
            "course_code": a.course_code,
            "semester_code": a.semester_code,
            "type": a.type,
            "deadline": a.deadline,
            "recommended_deadline": getattr(a, 'recommended_deadline', None),
            "is_completed": user_data.get(a.id, {}).get("completed", False),
            "grade": user_data.get(a.id, {}).get("grade", None),
            "attachments": attachments
        })
        
    return results

@app.post("/api/v2/assignments")
def create_assignment(assignment: AssignmentCreate, current_user: dict = Depends(get_write_user),
                      db: Session = Depends(get_db)):
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()

    new_assignment = DBAssignment(
        **assignment.dict(exclude={"user_id"}),
        user_id=current_user.get("id"),
        semester_code=get_active_semester_code(db)
    )
    db.add(new_assignment)
    db.flush()

    # Send for admin approval if not owner or admin
    if user and user.role not in ["admin", "owner"] and assignment.course_code != "9990999":
        audit_log = DBAuditLog(
            user_id=user.id,
            action="CREATE",
            entity_type="ASSIGNMENT",
            entity_id=f"{new_assignment.id}:{new_assignment.course_code} - {new_assignment.title}",
            new_data=json.dumps(assignment.dict()),
            status="PENDING"
        )
        db.add(audit_log)

    db_course = db.query(DBCourse).filter(DBCourse.code == assignment.course_code).first()
    if db_course:
        touch_course_vitality(db, assignment.course_code)

    db.commit()
    db.refresh(new_assignment)
    return new_assignment


@app.put("/api/v2/assignments/{assignment_id}")
def update_assignment(assignment_id: int, assignment: AssignmentCreate,
                      current_user: dict = Depends(get_write_user),
                      db: Session = Depends(get_db)):
    db_assignment = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()
    if not db_assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    ensure_assignment_visible(db_assignment, current_user["id"])
    if assignment.course_code == "9990999" and db_assignment.course_code != "9990999" \
            and db_assignment.user_id != current_user["id"]:
        raise HTTPException(status_code=403, detail="Cannot move a public assignment into private tasks")

    old_data = {
        "title": db_assignment.title,
        "course_code": db_assignment.course_code,
        "type": db_assignment.type,
        "deadline": db_assignment.deadline,
        "recommended_deadline": getattr(db_assignment, 'recommended_deadline', None)
    }

    # Always apply changes optimistically
    for key, value in assignment.dict(exclude={"user_id"}).items():
        setattr(db_assignment, key, value)

    # Send for admin approval if not owner or admin
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    is_trusted = bool(user) and (user.role in ["admin", "owner"] or user.id == db_assignment.user_id)
    if not is_trusted and assignment.course_code != "9990999":
        audit_log = DBAuditLog(
            user_id=user.id,
            action="UPDATE",
            entity_type="ASSIGNMENT",
            entity_id=f"{db_assignment.id}:{db_assignment.course_code} - {db_assignment.title}",
            old_data=json.dumps(old_data),
            new_data=json.dumps(assignment.dict()),
            status="PENDING"  # Stored for Admin Approval
        )
        db.add(audit_log)

    db_course = db.query(DBCourse).filter(DBCourse.code == assignment.course_code).first()
    if db_course:
        touch_course_vitality(db, assignment.course_code)

    db.commit()
    db.refresh(db_assignment)
    return db_assignment


@app.post("/api/v2/attachments/{attachment_id}/like")
def toggle_like(attachment_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    existing_like = db.query(DBAttachmentLike).filter(
        DBAttachmentLike.user_id == current_user["id"],
        DBAttachmentLike.attachment_id == attachment_id
    ).first()

    if existing_like:
        db.delete(existing_like)
    else:
        new_like = DBAttachmentLike(user_id=current_user["id"], attachment_id=attachment_id)
        db.add(new_like)

    db.commit()
    return {"success": True}


@app.delete("/api/v2/assignments/{assignment_id}")
def delete_assignment(assignment_id: int, current_user: dict = Depends(get_write_user),
                      db: Session = Depends(get_db)):
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    db_assignment = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()

    if not db_assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    ensure_assignment_visible(db_assignment, current_user["id"])
    if (not user or user.role not in ["admin", "owner"]) and len(db_assignment.attachments) > 0:
        raise HTTPException(
            status_code=400, 
            detail="Cannot delete assignment because it has attachments. Delete the attachments first."
        )

    is_trusted = bool(user) and (user.role in ["admin", "owner"] or user.id == db_assignment.user_id)

    # If untrusted, just create the ticket and leave the data alone!
    if not is_trusted and db_assignment.course_code != "9990999":
        audit_log = DBAuditLog(
            user_id=user.id,
            action="DELETE",
            entity_type="ASSIGNMENT",
            entity_id=f"{db_assignment.id}:{db_assignment.course_code} - {db_assignment.title}",
            old_data="{}",  # No snapshot needed, the data is still safely in the DB!
            status="PENDING"
        )
        db.add(audit_log)
        db.commit()
        return {"success": True, "status": "pending_approval"}

    # Execute the full deep sweep immediately for trusted users
    db.query(DBAuditLog).filter(
        DBAuditLog.entity_type == "ASSIGNMENT",
        DBAuditLog.entity_id.like(f"{db_assignment.id}:%")
    ).delete(synchronize_session=False)

    db.query(DBUserAssignment).filter(DBUserAssignment.assignment_id == db_assignment.id).delete(
        synchronize_session=False)

    for attachment in db_assignment.attachments:
        db.query(DBAttachmentLike).filter(DBAttachmentLike.attachment_id == attachment.id).delete(
            synchronize_session=False)
        try:
            s3_client.delete_object(Bucket=BUCKET_NAME, Key=attachment.object_name)
        except Exception:
            pass
        db.delete(attachment)

    if getattr(db_assignment, 'moodle_uid', None):
            hidden_record = DBHiddenMoodleUID(
                moodle_uid=db_assignment.moodle_uid,
                deleted_by=user.id
            )
            db.merge(hidden_record)

    db.delete(db_assignment)

    db_course = db.query(DBCourse).filter(DBCourse.code == db_assignment.course_code).first()
    if db_course:
        touch_course_vitality(db, str(db_assignment.course_code))

    db.commit()
    return {"success": True}


@app.post("/api/v2/assignments/{assignment_id}/toggle")
def toggle_assignment(assignment_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    assignment = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    ensure_assignment_visible(assignment, current_user["id"])
    existing_link = db.query(DBUserAssignment).filter(
        DBUserAssignment.user_id == current_user['id'],
        DBUserAssignment.assignment_id == assignment_id
    ).first()

    if existing_link:
        # If it exists, they are un-checking the assignment
        db.delete(existing_link)
    else:
        # If it doesn't exist, they are checking it off
        new_link = DBUserAssignment(user_id=current_user['id'], assignment_id=assignment_id)
        db.add(new_link)
        
    db.commit()
    return {"status": "success"}


@app.post("/api/v2/assignments/{assignment_id}/grade")
def update_assignment_grade(assignment_id: int, grade_data: GradeUpdate, current_user: dict = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    assignment = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    ensure_assignment_visible(assignment, current_user["id"])
    entry = db.query(DBUserAssignment).filter_by(user_id=current_user["id"], assignment_id=assignment_id).first()
    if not entry:
        entry = DBUserAssignment(user_id=current_user["id"], assignment_id=assignment_id, grade=grade_data.grade)
        db.add(entry)
    else:
        entry.grade = grade_data.grade
    db.commit()
    return {"success": True}


@app.post("/api/v2/sync/moodle")
def sync_moodle_calendar_api(req: MoodleSyncRequest, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if not req.ics_url.startswith("http") or "moodle" not in req.ics_url.lower():
        raise HTTPException(status_code=400, detail="Invalid Moodle Calendar URL")

    # Save the link (encrypted) for the nightly background job. This
    # commits before the sync attempt, so a fetch failure (e.g. the
    # Technion firewall timeout) must not make the UI think the link
    # was not saved: report link_saved in the sync result/error.
    db_user = db.query(DBUser).filter(DBUser.id == current_user['id']).first()
    link_saved = False
    if db_user:
        try:
            already_saved = decrypt_moodle_link(db_user.moodle_ics_url) == req.ics_url
        except Exception:
            already_saved = False
        if not already_saved:
            try:
                db_user.moodle_ics_url = encrypt_moodle_link(req.ics_url)
            except RuntimeError as e:
                raise HTTPException(status_code=500, detail={"message": str(e), "link_saved": False})
            db.commit()
        link_saved = True

    return _run_manual_moodle_sync(req.ics_url, current_user['id'], db, link_saved=link_saved)


def _run_manual_moodle_sync(ics_url: str, user_id: int, db: Session, link_saved: bool = False):
    """Shared manual-sync path (pasted link and stored link): same fetch,
    parse, and error mapping either way. The URL (authtoken) is never
    returned to the client or logged. Errors carry a structured detail
    {message, link_saved} so the UI can show the saved-link state even
    when the sync itself fails."""
    try:
        count = process_moodle_link(ics_url, user_id, db)
        return {"status": "success", "synced_count": count, "link_saved": link_saved}
    except MoodleFetchError as e:
        print(f"Manual Sync fetch error kind={e.kind}: {e.detail}")
        db.rollback()
        raise HTTPException(
            status_code=400 if e.kind == "invalid_url" else 502,
            detail={"message": f"Moodle fetch failed ({e.kind}): {e.detail}", "link_saved": link_saved},
        )
    except MoodleParseError as e:
        print(f"Manual Sync parse error: {e}")
        db.rollback()
        raise HTTPException(status_code=502, detail={"message": str(e), "link_saved": link_saved})
    except Exception as e:
        print(f"Manual Sync Error: {type(e).__name__}: {e}")
        db.rollback()
        raise HTTPException(status_code=500, detail={"message": "Failed to parse Moodle calendar", "link_saved": link_saved})


@app.post("/api/v2/sync/moodle/stored")
def sync_moodle_stored_link_api(db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    """Sync now using the link already saved (encrypted) for this user.

    The saved link is masked in /users/me, so the browser cannot re-send
    it; decrypt server-side and run the same sync as a pasted link. The
    authtoken never reaches the browser."""
    db_user = db.query(DBUser).filter(DBUser.id == current_user['id']).first()
    if not db_user or not db_user.moodle_ics_url:
        raise HTTPException(status_code=400, detail="No saved Moodle calendar link; paste a link first")
    try:
        ics_url = decrypt_moodle_link(db_user.moodle_ics_url)
    except Exception:
        raise HTTPException(status_code=500, detail="Saved Moodle link could not be decrypted; paste the link again")
    if not ics_url:
        raise HTTPException(status_code=400, detail="No saved Moodle calendar link; paste a link first")
    return _run_manual_moodle_sync(ics_url, current_user['id'], db, link_saved=True)


@app.delete("/api/v2/sync/moodle/link")
def delete_moodle_link(db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    """Forget the user's stored Moodle calendar link (authtoken)."""
    db_user = db.query(DBUser).filter(DBUser.id == current_user['id']).first()
    if db_user:
        db_user.moodle_ics_url = None
        db.commit()
    return {"status": "success"}


@app.post("/api/v2/sync/moodle/upload")
async def sync_moodle_calendar_upload(file: UploadFile = File(...), db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    """Fallback for when Moodle cannot be fetched server-side (e.g. the
    Technion firewall drops traffic from the hosting VM): the user downloads
    the .ics export from Moodle and uploads it here. Same parser as the
    link sync, and the authtoken never leaves the user's machine."""
    content = await file.read(5 * 1024 * 1024 + 1)
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="ICS file is larger than 5 MB")
    body_kind = _classify_moodle_body(content)
    if body_kind != "ical":
        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not an ICS calendar (detected: {body_kind}); "
                   "export it from Moodle via Calendar > Export calendar > Export",
        )
    try:
        count = process_moodle_ics(content, current_user['id'], db, source="upload")
        return {"status": "success", "synced_count": count}
    except MoodleParseError as e:
        print(f"Manual Sync upload parse error: {e}")
        db.rollback()
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        print(f"Manual Sync upload error: {type(e).__name__}: {e}")
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to parse Moodle calendar")


# --- Grades Routes ---
@app.get("/api/v2/users/me/grades")
def get_my_grades(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.query(DBUserGrade).filter(DBUserGrade.user_id == current_user['id']).all()


@app.post("/api/v2/users/me/grades")
def add_my_grade(grade: GradeCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    # 1. Create the course in the global table if it doesn't exist yet
    ensure_course_exists(db, grade.course_code, grade.course_name)

    # 2. Add the grade
    new_grade = DBUserGrade(
        user_id=current_user['id'],
        course_code=grade.course_code,
        course_name=grade.course_name,
        credits=grade.credits,
        score=grade.score if not grade.is_pass_fail else None,
        is_pass_fail=grade.is_pass_fail
    )
    db.add(new_grade)
    db.commit()
    return recalculate_user_gpa(current_user['id'], db)


@app.put("/api/v2/users/me/grades/{grade_id}")
def edit_my_grade(grade_id: int, grade: GradeCreate, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    existing_grade = db.query(DBUserGrade).filter(DBUserGrade.id == grade_id, DBUserGrade.user_id == current_user['id']).first()
    if not existing_grade:
        raise HTTPException(status_code=404, detail="Grade not found")

    ensure_course_exists(db, grade.course_code, grade.course_name)

    existing_grade.course_code = grade.course_code
    existing_grade.course_name = grade.course_name
    existing_grade.credits = grade.credits
    existing_grade.score = grade.score if not grade.is_pass_fail else None
    existing_grade.is_pass_fail = grade.is_pass_fail

    db.commit()
    return recalculate_user_gpa(current_user['id'], db)


@app.delete("/api/v2/users/me/grades/{grade_id}")
def delete_my_grade(grade_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    grade = db.query(DBUserGrade).filter(DBUserGrade.id == grade_id, DBUserGrade.user_id == current_user['id']).first()
    if grade:
        db.delete(grade)
        db.commit()
    return recalculate_user_gpa(current_user['id'], db)


@app.post("/api/v2/users/me/grades/import")
async def import_transcript(
    file: UploadFile = File(...), 
    current_user: dict = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Transcript PDF is larger than 10 MB")
    imported_count = 0
    
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        if len(pdf.pages) > 50:
            raise HTTPException(status_code=400, detail="Transcript PDF has too many pages")
        for page in pdf.pages:
            text = page.extract_text(layout=True)
            if not text:
                continue
                
            for line in text.split('\n'):
                line = line.strip()
                if not line:
                    continue
                
                # Split by large visual gaps (2 or more spaces)
                columns = re.split(r'\s{2,}', line)
                
                # We expect exactly 4 main columns for a valid grade row
                if len(columns) < 4:
                    continue
                
                # columns[0] = Semester
                # columns[1] = Score / Grade
                # columns[2] = Credits
                # columns[3] = Name + Course Code
                
                # Look for the 8-digit code at the end of the 4th column
                code_match = re.search(r'(0\d{7}|10\d{7})$', columns[3])
                if not code_match:
                    continue
                    
                raw_code = code_match.group(1)
                course_code = raw_code.lstrip('0')
                
                try:
                    # 1. Parse Name (Remove the code, strip spaces, and reverse the Hebrew)
                    raw_name = columns[3].replace(raw_code, '').strip()
                    extracted_name = reverse_hebrew(raw_name)
                    if not extracted_name:
                        extracted_name = f"קורס {course_code}"
                        
                    # 2. Parse Credits
                    credits = float(columns[2])
                    
                    # 3. Parse Score / Pass-Fail
                    raw_score = columns[1]
                    score = None
                    is_pass_fail = False
                    
                    # Because the PDF text is reversed, the pass/fail keywords will also be reversed (e.g., 'רבוע' instead of 'עובר')
                    pass_fail_keywords = ["פטור", "עובר", "השלים", "Pass", "Exempt", "רוטפ", "רבוע", "םילשה"]
                    if any(kw in raw_score for kw in pass_fail_keywords):
                        is_pass_fail = True
                    else:
                        score = float(raw_score)
                        
                    # 4. Save to Database
                    existing = db.query(DBUserGrade).filter(
                        DBUserGrade.user_id == current_user["id"],
                        DBUserGrade.course_code == course_code
                    ).first()
                    
                    if existing:
                        existing.score = score
                        existing.credits = credits
                        existing.is_pass_fail = is_pass_fail
                    else:
                        # Check catalog for official name, fallback to the reversed PDF name
                        course = db.query(DBCourse).filter(DBCourse.code == course_code).first()
                        final_name = course.name if course else extracted_name
                        
                        new_grade = DBUserGrade(
                            user_id=current_user["id"],
                            course_code=course_code,
                            course_name=final_name,
                            credits=credits,
                            score=score,
                            is_pass_fail=is_pass_fail
                        )
                        db.add(new_grade)
                        
                    imported_count += 1
                except Exception as e:
                    print(f"Transcript parse skip: {type(e).__name__}")
                    continue
                    
    db.commit()
    return {"message": "Success", "imported": imported_count}

# --- Calendar Routes ---
@app.post("/api/v2/calendar/feed-token")
def mint_calendar_feed_token(current_user: dict = Depends(get_current_user)):
    """Scoped, feed-only token for calendar apps (never the full auth JWT)."""
    token = jwt.encode(
        {"id": current_user["id"], "scope": "calendar_feed",
         "exp": datetime.utcnow() + timedelta(days=180)},
        JWT_SECRET, algorithm="HS256")
    return {"token": token}


@app.get("/api/v2/calendar/feed")
def get_calendar_feed(token: Optional[str] = None, courses: Optional[str] = None, db: Session = Depends(get_db)):
    target_courses = []
    user_id = None

    if token:
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
            if payload.get("scope") != "calendar_feed":
                raise ValueError("not a calendar feed token")
            user_id = payload.get("id")
            user = db.query(DBUser).filter(DBUser.id == user_id).first()
            if user:
                target_courses = [c.code for c in user.followed_courses]
        except Exception:
            pass

    if not target_courses and courses:
        target_courses = [c.strip() for c in courses.split(",") if c.strip()]

    if not target_courses:
        assignments = []
    else:
        assignments = db.query(DBAssignment).filter(DBAssignment.course_code.in_(target_courses)).all()

    # Build a lookup so each event shows its own course name
    course_codes = {a.course_code for a in assignments if a.course_code}
    course_map = {
        c.code: c.name
        for c in db.query(DBCourse).filter(DBCourse.code.in_(course_codes)).all()
    } if course_codes else {}

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Teaspoon//IL",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Teaspoon Assignments",
        "X-WR-TIMEZONE:UTC"
    ]

    now_str = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")

    for a in assignments:
        if not a.deadline:
            continue
        if a.course_code == "9990999" and a.user_id != user_id:
            continue
        try:
            # Parse the deadline into a real datetime so we can shift it
            raw = a.deadline
            if "." in raw:
                raw = raw.split(".")[0]
            raw = raw.rstrip("Z")
            # Try the most common ISO formats
            try:
                end_dt = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                end_dt = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")

            start_dt = end_dt - timedelta(minutes=30)
            dt_end_str = end_dt.strftime("%Y%m%dT%H%M%SZ")
            dt_start_str = start_dt.strftime("%Y%m%dT%H%M%SZ")
        except Exception:
            continue

        title = (a.title or "Assignment").replace("\r", "").replace("\n", " ")
        # Resolve THIS assignment's course name individually
        course_name = course_map.get(a.course_code, a.course_code or "")
        course_label = f"{course_name}" if course_name and course_name != a.course_code else (a.course_code or "")
        desc = f"סוג: {a.type} | קורס: {course_label} - {a.course_code}".replace("\r", "").replace("\n", " ")

        lines.extend([
            "BEGIN:VEVENT",
            f"UID:assignment-{a.id}@teaspoon",
            f"DTSTAMP:{now_str}",
            f"DTSTART:{dt_start_str}",
            f"DTEND:{dt_end_str}",
            f"SUMMARY:{course_label} - {title}",
            f"DESCRIPTION:{desc}",
            "END:VEVENT"
        ])

    lines.append("END:VCALENDAR")
    ics_content = "\r\n".join(lines)

    return Response(content=ics_content, media_type="text/calendar",
                    headers={"Content-Disposition": 'attachment; filename="teaspoon.ics"'})


# --- File Attachments ---
@app.post("/api/v2/assignments/{assignment_id}/attachments")
async def upload_attachment(assignment_id: int, file: UploadFile = File(...), category: str = Form("assignment"),
                            current_user: dict = Depends(get_write_user), db: Session = Depends(get_db)):
    assignment = db.query(DBAssignment).filter(DBAssignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    ensure_assignment_visible(assignment, current_user["id"])

    ext = validate_upload(file)
    object_name = f"{uuid.uuid4()}{ext}"

    try:
        s3_client.upload_fileobj(file.file, BUCKET_NAME, object_name)
    except Exception as e:
        print(f"MinIO upload error: {e}"); raise HTTPException(status_code=500, detail="Upload failed")

    new_attachment = DBAttachment(assignment_id=assignment_id, user_id=current_user["id"], filename=file.filename,
                                  object_name=object_name, category=category)
    db.add(new_attachment)

    touch_course_vitality(db, str(assignment.course_code))
    db.commit()
    db.refresh(new_attachment)
    return {"id": new_attachment.id, "filename": new_attachment.filename, "category": new_attachment.category}


@app.put("/api/v2/attachments/{attachment_id}")
def update_attachment(attachment_id: int, data: AttachmentUpdate, current_user: dict = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    attachment = db.query(DBAttachment).filter(DBAttachment.id == attachment_id).first()
    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found")

    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    if attachment.user_id != current_user["id"] and user.role not in ["admin", "owner"]:
        raise HTTPException(status_code=403, detail="Not authorized to edit this file")
    # Extension is immutable: strip whatever was typed, keep the original.
    base = os.path.splitext(os.path.basename((data.filename or "").strip()))[0].strip()
    if not base:
        raise HTTPException(status_code=400, detail="Filename is empty")
    attachment.filename = base + os.path.splitext(attachment.filename or "")[1]
    db.commit()
    return {"success": True}


@app.delete("/api/v2/attachments/{attachment_id}")
def delete_attachment(attachment_id: int, current_user: dict = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    attachment = db.query(DBAttachment).filter(DBAttachment.id == attachment_id).first()
    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found")

    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    if attachment.user_id != current_user["id"] and user.role not in ["admin", "owner"]:
        raise HTTPException(status_code=403, detail="Not authorized to delete this file")

    try:
        s3_client.delete_object(Bucket=BUCKET_NAME, Key=attachment.object_name)
    except Exception:
        pass

    db.delete(attachment)
    db.commit()
    return {"success": True}


@app.get("/api/v2/attachments/{attachment_id}/generate-link")
def generate_download_link(attachment_id: int, current_user: dict = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    """Mints a fresh 60-second HMAC signature, only for visible attachments."""
    att = db.query(DBAttachment).filter(DBAttachment.id == attachment_id).first()
    if not att:
        raise HTTPException(status_code=404, detail="Attachment not found")
    assignment = db.query(DBAssignment).filter(DBAssignment.id == att.assignment_id).first()
    if assignment:
        ensure_assignment_visible(assignment, current_user["id"])
    query = generate_secure_download_query(attachment_id, kind="attachment", expires_in_seconds=60)
    return {"url": f"/api/v2/attachments/{attachment_id}/download{query}"}


@app.get("/api/v2/attachments/{attachment_id}/download")
def download_attachment(attachment_id: int, expires: int, sig: str, db: Session = Depends(get_db)):
    verify_download_signature("attachment", attachment_id, expires, sig)

    att = db.query(DBAttachment).filter(DBAttachment.id == attachment_id).first()
    if not att:
        raise HTTPException(status_code=404, detail="Attachment not found")

    try:
        s3_response = s3_client.get_object(Bucket=BUCKET_NAME, Key=att.object_name)

        content_type, _ = mimetypes.guess_type(att.filename)
        if os.path.splitext(att.filename or "")[1].lower() not in INLINE_SAFE_EXTS:
            content_type = "application/octet-stream"
        headers = safe_download_headers(att.filename)
        headers["Content-Length"] = str(s3_response.get('ContentLength', 0))
        print(f"Attachment download id={attachment_id} ext={os.path.splitext(att.filename or '')[1]} "
              f"disposition={headers['Content-Disposition'].split(';')[0]} bytes={headers['Content-Length']}")
        return StreamingResponse(
            file_stream(s3_response),
            media_type=content_type or "application/octet-stream",
            headers=headers
        )
    except Exception as e:
        print(f"MinIO Download Error: {e}")
        raise HTTPException(status_code=500, detail="Error retrieving file from storage")


# --- Summaries Routes ---
@app.get("/api/v2/summaries/{course_code}")
def get_summaries(course_code: str, optional_user: dict = Depends(get_optional_user), db: Session = Depends(get_db)):
    # Hide pending creations
    pending_logs = db.query(DBAuditLog.entity_id).filter(
        DBAuditLog.action == "CREATE",
        DBAuditLog.entity_type == "SUMMARY",
        DBAuditLog.status == "PENDING"
    ).all()
    pending_ids = [int(log[0].split(":")[0]) for log in pending_logs if ":" in log[0]]

    query = db.query(DBSummary).filter(DBSummary.course_code == course_code)
    if pending_ids:
        query = query.filter(DBSummary.id.notin_(pending_ids))

    summaries = query.all()
    results = []

    for s in summaries:
        secure_query = generate_secure_download_query(s.id, kind="summary", expires_in_seconds=3600)
        url = f"{MINIO_PUBLIC_URL}/api/v2/summaries/{s.id}/download{secure_query}"
        likes_count = db.query(DBSummaryLike).filter(DBSummaryLike.summary_id == s.id).count()
        is_liked = False
        if optional_user:
            is_liked = db.query(DBSummaryLike).filter(
                DBSummaryLike.summary_id == s.id,
                DBSummaryLike.user_id == optional_user["id"]
            ).first() is not None

        # Fetch uploader details
        uploader = db.query(DBUser).filter(DBUser.id == s.uploader_id).first()

        results.append({
            "id": s.id,
            "filename": s.filename,
            "url": url,
            "uploader_id": s.uploader_id,
            "uploader_name": uploader.name if uploader else "Unknown",
            "uploader_picture": uploader.picture if uploader else "",
            "upload_date": s.upload_date.isoformat(),
            "likes": likes_count,
            "isLikedByMe": is_liked,
            "semester_code": s.semester_code
        })

    results.sort(key=lambda x: (x["likes"], x["upload_date"]), reverse=True)
    return results


@app.post("/api/v2/summaries")
async def upload_summary(course_code: str = Form(...), filename: str = Form(...), file: UploadFile = File(...),
                         current_user: dict = Depends(get_write_user), db: Session = Depends(get_db)):
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    course = db.query(DBCourse).filter(DBCourse.code == course_code).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    ext = validate_upload(file)
    object_name = f"summary_{uuid.uuid4()}{ext}"

    try:
        s3_client.upload_fileobj(file.file, SUMMARIES_BUCKET, object_name)
    except Exception as e:
        print(f"MinIO upload error: {e}"); raise HTTPException(status_code=500, detail="Upload failed")

    new_summary = DBSummary(
        course_code=course_code,
        uploader_id=user.id,
        filename=filename,
        object_name=object_name,
        semester_code=get_active_semester_code(db)
    )
    db.add(new_summary)

    db.flush()
    if user.role not in ["admin", "owner"]:
        audit_log = DBAuditLog(
            user_id=user.id,
            action="CREATE",
            entity_type="SUMMARY",
            entity_id=f"{new_summary.id}:{course_code} - {filename}",
            new_data=json.dumps({"filename": filename}),
            status="PENDING"
        )
        db.add(audit_log)

    touch_course_vitality(db, course_code)

    db.commit()
    db.refresh(new_summary)
    return {"success": True, "id": new_summary.id}


@app.put("/api/v2/summaries/{summary_id}")
async def update_summary(summary_id: int, filename: str = Form(...), file: Optional[UploadFile] = File(None),
                         current_user: dict = Depends(get_write_user), db: Session = Depends(get_db)):
    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    summary = db.query(DBSummary).filter(DBSummary.id == summary_id).first()

    if not summary:
        raise HTTPException(status_code=404, detail="Summary not found")

    if summary.uploader_id != user.id and user.role not in ["admin", "owner"]:
        raise HTTPException(status_code=403, detail="Not authorized to edit this summary")

    if os.path.splitext(filename or "")[1].lower() not in ALLOWED_UPLOAD_EXTS:
        raise HTTPException(status_code=400, detail="File type is not allowed")
    old_filename = summary.filename
    summary.filename = filename

    # Overwrite file in MinIO if provided
    if file:
        validate_upload(file)
        try:
            s3_client.upload_fileobj(file.file, SUMMARIES_BUCKET, summary.object_name)
        except Exception as e:
            print(f"MinIO upload error: {e}"); raise HTTPException(status_code=500, detail="Upload failed")

    db.flush()
    if user.role not in ["admin", "owner"]:
        audit_log = DBAuditLog(
            user_id=user.id,
            action="UPDATE",
            entity_type="SUMMARY",
            entity_id=f"{summary.id}:{summary.course_code} - {summary.filename}",
            old_data=json.dumps({"filename": old_filename}),
            new_data=json.dumps({"filename": filename, "file_updated": file is not None}),
            status="PENDING"
        )
        db.add(audit_log)

    touch_course_vitality(db, str(summary.course_code))
    db.commit()
    return {"success": True}


@app.get("/api/v2/admin/summaries/{summary_id}/preview")
def admin_preview_summary(summary_id: int, token: str, db: Session = Depends(get_db)):
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        user = db.query(DBUser).filter(DBUser.id == payload.get("id")).first()
        if not user or user.role not in ["admin", "owner"]:
            raise HTTPException(status_code=403, detail="Admin access required")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    summary = db.query(DBSummary).filter(DBSummary.id == summary_id).first()
    if not summary:
        raise HTTPException(status_code=404, detail="Summary not found")

    try:
        s3_response = s3_client.get_object(Bucket=SUMMARIES_BUCKET, Key=summary.object_name)
        content_type, _ = mimetypes.guess_type(summary.filename)
        if os.path.splitext(summary.filename or "")[1].lower() not in INLINE_SAFE_EXTS:
            content_type = "application/octet-stream"
        return StreamingResponse(
            file_stream(s3_response),
            media_type=content_type or "application/octet-stream",
            headers=safe_download_headers(summary.filename)
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Storage read error")


@app.post("/api/v2/summaries/{summary_id}/like")
def toggle_summary_like(summary_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    existing_like = db.query(DBSummaryLike).filter(
        DBSummaryLike.user_id == current_user["id"],
        DBSummaryLike.summary_id == summary_id
    ).first()

    if existing_like:
        db.delete(existing_like)
    else:
        new_like = DBSummaryLike(user_id=current_user["id"], summary_id=summary_id)
        db.add(new_like)

    db.commit()
    return {"success": True}


@app.delete("/api/v2/summaries/{summary_id}")
def delete_summary(summary_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    summary = db.query(DBSummary).filter(DBSummary.id == summary_id).first()
    if not summary:
        raise HTTPException(status_code=404, detail="Summary not found")

    user = db.query(DBUser).filter(DBUser.id == current_user["id"]).first()
    if summary.uploader_id != current_user["id"] and user.role not in ["admin", "owner"]:
        raise HTTPException(status_code=403, detail="Not authorized to delete this summary")

    try:
        s3_client.delete_object(Bucket=SUMMARIES_BUCKET, Key=summary.object_name)
    except Exception:
        pass

    db.query(DBSummaryLike).filter(DBSummaryLike.summary_id == summary_id).delete()
    db.delete(summary)
    touch_course_vitality(db, str(summary.course_code))
    db.commit()
    return {"success": True}


@app.get("/api/v2/summaries/{summary_id}/download")
def download_summary(summary_id: int, expires: int, sig: str, db: Session = Depends(get_db)):
    verify_download_signature("summary", summary_id, expires, sig)

    summary = db.query(DBSummary).filter(DBSummary.id == summary_id).first()
    if not summary:
        raise HTTPException(status_code=404, detail="Summary not found")

    try:
        s3_response = s3_client.get_object(Bucket=SUMMARIES_BUCKET, Key=summary.object_name)

        # Extract the missing extension from the S3 object key (e.g., ".pdf")
        _, ext = os.path.splitext(summary.object_name)

        # Stitch the extension back onto the clean Hebrew name
        full_filename = summary.filename
        if ext and not full_filename.lower().endswith(ext.lower()):
            full_filename += ext

        # URL-encode it safely
        encoded_filename = quote(full_filename)

        if os.path.splitext(full_filename)[1].lower() in INLINE_SAFE_EXTS:
            content_type, _ = mimetypes.guess_type(full_filename)
        else:
            content_type = "application/octet-stream"
        headers = safe_download_headers(full_filename)
        headers["Content-Length"] = str(s3_response.get('ContentLength', 0))
        return StreamingResponse(file_stream(s3_response), media_type=content_type, headers=headers)
    except HTTPException:
        raise
    except Exception as e:
        print(f"Summary download error: {e}")
        raise HTTPException(status_code=500, detail="Error retrieving file from storage")


# --- Admin Dashboard Routes ---
@app.get("/api/v2/admin/users")
def get_all_users(admin: DBUser = Depends(get_admin_user), db: Session = Depends(get_db)):
    users = db.query(DBUser).all()
    return [{"id": u.id, "name": u.name, "email": u.email, "role": u.role, "picture": u.picture} for u in users]


@app.put("/api/v2/admin/users/{target_user_id}/role")
def update_user_role(target_user_id: int, role_data: RoleUpdate, admin: DBUser = Depends(get_admin_user),
                     db: Session = Depends(get_db)):
    if role_data.role not in ["admin", "user", "restricted"]:
        raise HTTPException(status_code=400, detail="Invalid role definition")

    user = db.query(DBUser).filter(DBUser.id == target_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if user.role == "owner":
        raise HTTPException(status_code=403, detail="Cannot modify the role of an owner.")

    user.role = role_data.role
    db.commit()
    return {"success": True, "new_role": user.role}


@app.get("/api/v2/admin/logs")
def get_audit_logs(limit: int = 50, admin: DBUser = Depends(get_admin_user), db: Session = Depends(get_db)):
    # Only fetch PENDING logs!
    logs = db.query(DBAuditLog).filter(DBAuditLog.status == "PENDING").order_by(DBAuditLog.id.desc()).limit(max(1, min(limit, 200))).all()

    result = []
    for log in logs:
        user = db.query(DBUser).filter(DBUser.id == log.user_id).first()
        result.append({
            "id": log.id,
            "user_name": user.name if user else "Unknown User",
            "user_email": user.email if user else "unknown@email.com",
            "action": log.action,
            "entity_type": log.entity_type,
            "entity_id": log.entity_id,
            "old_data": log.old_data,
            "new_data": log.new_data,
            "status": log.status,
            "created_at": log.created_at
        })
    return result


@app.post("/api/v2/admin/logs/{log_id}/approve")
def approve_change(log_id: int, admin: DBUser = Depends(get_admin_user), db: Session = Depends(get_db)):
    log = db.query(DBAuditLog).filter(DBAuditLog.id == log_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")

    # Deleting all traces of the assignment
    if log.action == "DELETE" and log.entity_type == "ASSIGNMENT":
        real_id = int(log.entity_id.split(":")[0]) if ":" in log.entity_id else int(log.entity_id)
        db_assignment = db.query(DBAssignment).filter(DBAssignment.id == real_id).first()

        if db_assignment:
            # Sweep user grades
            db.query(DBUserAssignment).filter(DBUserAssignment.assignment_id == real_id).delete(
                synchronize_session=False)

            # Sweep attachments, likes, and MinIO files
            for attachment in db_assignment.attachments:
                db.query(DBAttachmentLike).filter(DBAttachmentLike.attachment_id == attachment.id).delete(
                    synchronize_session=False)
                try:
                    s3_client.delete_object(Bucket=BUCKET_NAME, Key=attachment.object_name)
                except Exception:
                    pass
                db.delete(attachment)

            # Sweep old audit logs (but spare this current ticket until the end!)
            db.query(DBAuditLog).filter(
                DBAuditLog.entity_type == "ASSIGNMENT",
                DBAuditLog.entity_id.like(f"{real_id}:%"),
                DBAuditLog.id != log.id
            ).delete(synchronize_session=False)

            # Trigger course vitality
            db_course = db.query(DBCourse).filter(DBCourse.code == db_assignment.course_code).first()
            if db_course:
                db_course.last_edited = datetime.utcnow()

            if getattr(db_assignment, 'moodle_uid', None):
                hidden_record = DBHiddenMoodleUID(
                    moodle_uid=db_assignment.moodle_uid,
                    deleted_by=admin.id  # Logging the admin who approved it!
                )
                db.merge(hidden_record)

            # elete the assignment
            db.delete(db_assignment)

    db.delete(log)
    db.commit()
    return {"success": True, "message": "Change approved and log cleared."}


@app.post("/api/v2/admin/logs/{log_id}/revert")
def revert_change(log_id: int, admin: DBUser = Depends(get_admin_user), db: Session = Depends(get_db)):
    log = db.query(DBAuditLog).filter(DBAuditLog.id == log_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")

    if log.entity_type == "ASSIGNMENT":
        real_id = int(log.entity_id.split(":")[0]) if ":" in log.entity_id else int(log.entity_id)
        if log.action == "UPDATE":
            old_data = json.loads(log.old_data)
            assignment = db.query(DBAssignment).filter(DBAssignment.id == real_id).first()
            if assignment:
                for key, value in old_data.items():
                    setattr(assignment, key, value)
        elif log.action == "CREATE":
            # Reverting a creation means deleting it
            assignment = db.query(DBAssignment).filter(DBAssignment.id == real_id).first()
            if assignment:
                db.delete(assignment)
        elif log.action == "DELETE":
            # Deletion only actually happens if the log is approved
            pass
        else:
            raise HTTPException(status_code=400, detail="Invalid action for reversion")

    elif log.entity_type == "COURSE":
        course = db.query(DBCourse).filter(DBCourse.code == log.entity_id).first()
        if log.action == "CREATE":
            if course: db.delete(course)
        elif log.action == "UPDATE":
            old_data = json.loads(log.old_data)
            if course:
                for key, value in old_data.items():
                    setattr(course, key, value)

    elif log.entity_type == "SUMMARY":
        real_id = int(log.entity_id.split(":")[0]) if ":" in log.entity_id else int(log.entity_id)
        if log.action == "CREATE":
            summary = db.query(DBSummary).filter(DBSummary.id == real_id).first()
            if summary:
                try:
                    s3_client.delete_object(Bucket=SUMMARIES_BUCKET, Key=summary.object_name)
                except Exception:
                    pass
                db.query(DBSummaryLike).filter(DBSummaryLike.summary_id == real_id).delete(synchronize_session=False)
                db.delete(summary)

    db.delete(log)
    db.commit()
    return {"success": True, "message": "Change reverted."}


@app.post("/api/v2/admin/logs/{log_id}/reject_and_block")
def reject_and_block(log_id: int, admin: DBUser = Depends(get_admin_user), db: Session = Depends(get_db)):
    log = db.query(DBAuditLog).filter(DBAuditLog.id == log_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")

    # 1. Block the spammer (unless they are somehow an admin/owner)
    spammer = db.query(DBUser).filter(DBUser.id == log.user_id).first()
    if spammer and spammer.role not in ["admin", "owner"]:
        spammer.role = "restricted"

    # 2. Extract the real ID using the new format
    real_id_str = log.entity_id.split(":")[0] if ":" in log.entity_id else log.entity_id

    # 3. Revert the change (identical to revert logic)
    if log.entity_type == "ASSIGNMENT":
        real_id = int(real_id_str)
        if log.action == "UPDATE":
            old_data = json.loads(log.old_data)
            assignment = db.query(DBAssignment).filter(DBAssignment.id == real_id).first()
            if assignment:
                for key, value in old_data.items():
                    setattr(assignment, key, value)
        elif log.action == "CREATE":
            assignment = db.query(DBAssignment).filter(DBAssignment.id == real_id).first()
            if assignment:
                db.delete(assignment)
        elif log.action == "DELETE":
            pass

    elif log.entity_type == "COURSE":
        course = db.query(DBCourse).filter(DBCourse.code == real_id_str).first()
        if log.action == "CREATE" and course:
            db.delete(course)
        elif log.action == "UPDATE" and course:
            for key, value in json.loads(log.old_data).items():
                setattr(course, key, value)

    elif log.entity_type == "SUMMARY":
        real_id = int(log.entity_id.split(":")[0]) if ":" in log.entity_id else int(log.entity_id)
        if log.action == "CREATE":
            summary = db.query(DBSummary).filter(DBSummary.id == real_id).first()
            if summary:
                try:
                    s3_client.delete_object(Bucket=SUMMARIES_BUCKET, Key=summary.object_name)
                except Exception:
                    pass
                db.query(DBSummaryLike).filter(DBSummaryLike.summary_id == real_id).delete(synchronize_session=False)
                db.delete(summary)

    db.delete(log)
    db.commit()
    return {"success": True, "message": "Change reverted and user restricted."}


@app.get("/api/v2/admin/assignments/merge-candidates")
def get_merge_candidates(db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    """Finds courses that have both manual assignments and Moodle assignments for potential merging."""
    if current_user.get('role') not in ['owner', 'admin']:
        raise HTTPException(status_code=403, detail="Not authorized")

    # Get assignments from the last 60 days and future
    recent_limit_str = (datetime.utcnow() - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
    assignments = db.query(DBAssignment).filter(DBAssignment.deadline >= recent_limit_str).all()

    grouped = defaultdict(list)
    for a in assignments:
        safe_deadline = a.deadline if isinstance(a.deadline, str) else a.deadline.isoformat()
        grouped[a.course_code].append({
            "id": a.id,
            "title": a.title,
            "deadline": safe_deadline,
            "has_moodle_uid": bool(a.moodle_uid),
            "moodle_uid": a.moodle_uid
        })

    # Only return courses that actually have a mix of Moodle and Manual assignments
    res = {}
    for code, items in grouped.items():
        has_moodle = any(i['has_moodle_uid'] for i in items)
        has_manual = any(not i['has_moodle_uid'] for i in items)
        if has_moodle and has_manual and len(items) > 1:
            res[code] = items

    return res


@app.post("/api/v2/admin/assignments/merge")
def merge_assignments_manual(req: MergeAssignmentsRequest, db: Session = Depends(get_db),
                             current_user: dict = Depends(get_current_user)):
    """Merges a Moodle assignment into a manual one, preserving internal ID and statuses."""
    if current_user.get('role') not in ['owner', 'admin']:
        raise HTTPException(status_code=403)

    target = db.query(DBAssignment).filter(DBAssignment.id == req.target_id).first()
    source = db.query(DBAssignment).filter(DBAssignment.id == req.source_id).first()

    if not target or not source:
        raise HTTPException(status_code=404, detail="Assignment not found")

    # Transfer Moodle properties to the target
    target.moodle_uid = source.moodle_uid
    target.deadline = source.deadline  # Trust Moodle's deadline

    # Delete the duplicate source (Orphans from the source are fine, as it's the duplicate)
    db.delete(source)
    db.commit()

    return {"status": "success"}


@app.get("/api/v2/users/leaderboard")
def get_leaderboard(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    ACTIVE_SEMESTER = get_active_semester_code(db)
    users = db.query(DBUser).all()
    
    # Grab vault stats just in case you manually granted points
    stats = db.query(DBUserStat).all()
    stats_map = {s.user_id: s.lifetime_likes for s in stats}

    # --- SEMESTER LIKES (Filtered) ---
    sem_attachments = db.query(DBAttachment.user_id, func.count(DBAttachmentLike.id).label("likes")) \
        .join(DBAttachmentLike, DBAttachment.id == DBAttachmentLike.attachment_id) \
        .join(DBAssignment, DBAttachment.assignment_id == DBAssignment.id) \
        .filter(DBAssignment.semester_code == ACTIVE_SEMESTER) \
        .group_by(DBAttachment.user_id).all()
    sem_map = {row.user_id: row.likes for row in sem_attachments}

    sem_summaries = db.query(DBSummary.uploader_id, func.count(DBSummaryLike.id).label("likes")) \
        .join(DBSummaryLike, DBSummary.id == DBSummaryLike.summary_id) \
        .filter(DBSummary.semester_code == ACTIVE_SEMESTER) \
        .group_by(DBSummary.uploader_id).all()
    sem_sum_map = {row.uploader_id: row.likes for row in sem_summaries}

    # --- LIFETIME LIKES (Unfiltered - counts EVERYTHING) ---
    life_attachments = db.query(DBAttachment.user_id, func.count(DBAttachmentLike.id).label("likes")) \
        .join(DBAttachmentLike, DBAttachment.id == DBAttachmentLike.attachment_id) \
        .group_by(DBAttachment.user_id).all()
    life_map = {row.user_id: row.likes for row in life_attachments}

    life_summaries = db.query(DBSummary.uploader_id, func.count(DBSummaryLike.id).label("likes")) \
        .join(DBSummaryLike, DBSummary.id == DBSummaryLike.summary_id) \
        .group_by(DBSummary.uploader_id).all()
    life_sum_map = {row.uploader_id: row.likes for row in life_summaries}

    # --- BUILD BOARDS ---
    semester_board = []
    all_time_board = []

    for u in users:
        sem_score = sem_map.get(u.id, 0) + sem_sum_map.get(u.id, 0)
        # Lifetime is the true historical count + any manual vault points
        lifetime_score = life_map.get(u.id, 0) + life_sum_map.get(u.id, 0) + stats_map.get(u.id, 0)

        base_user = {"id": u.id, "name": u.name.split(' ')[0] if u.name else "Unknown", "picture": u.picture}
        semester_board.append({**base_user, "score": sem_score})
        all_time_board.append({**base_user, "score": lifetime_score})

    semester_board.sort(key=lambda x: x["score"], reverse=True)
    all_time_board.sort(key=lambda x: x["score"], reverse=True)

    def process_board(board):
        my_rank, my_entry = None, None
        for index, entry in enumerate(board):
            if entry["id"] == current_user["id"]:
                my_rank, my_entry = index + 1, entry
                break
        if not my_entry:
            my_entry = {"id": current_user["id"], "name": "Me", "picture": "", "score": 0}
            my_rank = len(board) + 1
        return {"top_3": [x for x in board[:3] if x["score"] > 0], "me": {"rank": my_rank, "entry": my_entry}}

    return {"semester": process_board(semester_board), "all_time": process_board(all_time_board)}

@app.post("/api/v2/users/me/progress/update")
def update_degree_progress(req: ProgressUpdateReq, db: Session = Depends(get_db),
                           current_user: dict = Depends(get_current_user)):
    # Fetch the actual SQLAlchemy database object
    db_user = db.query(DBUser).filter(DBUser.id == current_user['id']).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    # Stash the current state for the "Undo" feature (using 'or 0.0' to prevent NoneType math errors on fresh users)
    db_user.previous_total_credits = db_user.total_credits or 0.0
    db_user.previous_weighted_sum = db_user.weighted_sum or 0.0
    db_user.previous_binary_credits = db_user.binary_credits or 0.0

    # Apply the new math
    if req.is_redo:
        # Subtract the old course
        if req.old_was_pass_fail:
            db_user.binary_credits = (db_user.binary_credits or 0.0) - req.credits
        else:
            if req.old_score is None:
                raise HTTPException(status_code=400, detail="old_score required")
            db_user.total_credits = (db_user.total_credits or 0.0) - req.credits
            db_user.weighted_sum = (db_user.weighted_sum or 0.0) - (req.old_score * req.credits)

        # Add the new course
        if req.is_pass_fail:
            db_user.binary_credits = (db_user.binary_credits or 0.0) + req.credits
        else:
            if req.new_score is None:
                raise HTTPException(status_code=400, detail="new_score required")
            db_user.total_credits = (db_user.total_credits or 0.0) + req.credits
            db_user.weighted_sum = (db_user.weighted_sum or 0.0) + (req.new_score * req.credits)

    else:
        # Brand new course
        if req.is_pass_fail:
            db_user.binary_credits = (db_user.binary_credits or 0.0) + req.credits
        else:
            if req.new_score is None:
                raise HTTPException(status_code=400, detail="new_score required")
            db_user.total_credits = (db_user.total_credits or 0.0) + req.credits
            db_user.weighted_sum = (db_user.weighted_sum or 0.0) + (req.new_score * req.credits)

    db.commit()
    db.refresh(db_user)
    return {"id": db_user.id, "total_credits": db_user.total_credits,
            "weighted_sum": db_user.weighted_sum, "binary_credits": db_user.binary_credits,
            "previous_total_credits": db_user.previous_total_credits,
            "previous_weighted_sum": db_user.previous_weighted_sum,
            "previous_binary_credits": db_user.previous_binary_credits}


@app.post("/api/v2/users/me/progress/undo")
def undo_degree_progress(db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    db_user = db.query(DBUser).filter(DBUser.id == current_user['id']).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    db_user.total_credits = db_user.previous_total_credits or 0.0
    db_user.weighted_sum = db_user.previous_weighted_sum or 0.0
    db_user.binary_credits = db_user.previous_binary_credits or 0.0
    db.commit()
    db.refresh(db_user)
    return {"id": db_user.id, "total_credits": db_user.total_credits,
            "weighted_sum": db_user.weighted_sum, "binary_credits": db_user.binary_credits,
            "previous_total_credits": db_user.previous_total_credits,
            "previous_weighted_sum": db_user.previous_weighted_sum,
            "previous_binary_credits": db_user.previous_binary_credits}


@app.post("/api/v2/users/me/progress/reset")
def reset_degree_progress(db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    db_user = db.query(DBUser).filter(DBUser.id == current_user['id']).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    db_user.total_credits = 0.0
    db_user.weighted_sum = 0.0
    db_user.binary_credits = 0.0
    db_user.previous_total_credits = 0.0
    db_user.previous_weighted_sum = 0.0
    db_user.previous_binary_credits = 0.0
    db.commit()
    db.refresh(db_user)
    return {"id": db_user.id, "total_credits": db_user.total_credits,
            "weighted_sum": db_user.weighted_sum, "binary_credits": db_user.binary_credits,
            "previous_total_credits": db_user.previous_total_credits,
            "previous_weighted_sum": db_user.previous_weighted_sum,
            "previous_binary_credits": db_user.previous_binary_credits}


@app.post("/api/v2/users/me/intro-version")
def update_intro_version(req: UpdateVersionRequest, db: Session = Depends(get_db),
                         current_user: dict = Depends(get_current_user)):
    db_user = db.query(DBUser).filter(DBUser.id == current_user['id']).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    # Only update if the new version is strictly greater
    if req.version > (db_user.last_seen_version or 0):
        db_user.last_seen_version = req.version
        db.commit()

    return {"status": "success", "last_seen_version": db_user.last_seen_version}


# --- CHANGELOG ENDPOINTS ---
@app.get("/api/v2/changelogs")
def get_changelogs(db: Session = Depends(get_db)):
    logs = db.query(DBChangelog).order_by(DBChangelog.version.desc()).all()
    return [{
        "id": log.id,
        "version": log.version,
        "date": log.date_str,
        "title": log.title,
        "features": json.loads(log.features) if log.features else []
    } for log in logs]


@app.post("/api/v2/admin/changelogs")
def create_changelog(req: ChangelogPayload, db: Session = Depends(get_db),
                     current_user: dict = Depends(get_current_user)):
    if current_user.get('role') != 'owner':
        raise HTTPException(status_code=403, detail="Only owners can manage changelogs")

    new_log = DBChangelog(
        version=req.version,
        date_str=req.date_str,
        title=req.title,
        features=json.dumps([f.dict() for f in req.features])
    )
    db.add(new_log)
    db.commit()
    return {"status": "success"}


@app.put("/api/v2/admin/changelogs/{log_id}")
def update_changelog(log_id: int, req: ChangelogPayload, db: Session = Depends(get_db),
                     current_user: dict = Depends(get_current_user)):
    if current_user.get('role') != 'owner':
        raise HTTPException(status_code=403, detail="Only owners can manage changelogs")

    log = db.query(DBChangelog).filter(DBChangelog.id == log_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Changelog not found")

    log.version = req.version
    log.date_str = req.date_str
    log.title = req.title
    log.features = json.dumps([f.dict() for f in req.features])
    db.commit()
    return {"status": "success"}


@app.delete("/api/v2/admin/changelogs/{log_id}")
def delete_changelog(log_id: int, db: Session = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if current_user.get('role') != 'owner':
        raise HTTPException(status_code=403, detail="Only owners can manage changelogs")

    db.query(DBChangelog).filter(DBChangelog.id == log_id).delete()
    db.commit()
    return {"status": "success"}


# --- SEMESTERS ENDPOINTS ---
@app.get("/api/v2/semesters", response_model=List[SemesterOut])
def get_semesters(db: Session = Depends(get_db)):
    """Fetch the active 3 rolling semesters sorted by position (0=Current, 1=Previous, 2=Oldest)."""
    return db.query(DBSemester).order_by(DBSemester.position.asc()).all()


@app.post("/api/v2/admin/semesters/advance")
def advance_semester(payload: AdvanceSemesterPayload, 
                     admin: DBUser = Depends(get_admin_user), 
                     db: Session = Depends(get_db)):
    
    # Identify the oldest semester (position 2)
    oldest_sem = db.query(DBSemester).filter(DBSemester.position == 2).first()
    
    if oldest_sem:
        users = db.query(DBUser).all()
        for user in users:
            # Count valid likes from the oldest semester
            old_semester_likes = db.query(DBAttachmentLike).join(
                    DBAttachment, DBAttachmentLike.attachment_id == DBAttachment.id
                ).join(
                    DBAssignment, DBAttachment.assignment_id == DBAssignment.id
                ).filter(
                    DBAttachment.user_id == user.id,
                    DBAssignment.semester_code == oldest_sem.code
                ).count()
    
            if old_semester_likes > 0:
                stat = db.query(DBUserStat).filter(DBUserStat.user_id == user.id).first()
                if not stat:
                    stat = DBUserStat(user_id=user.id, lifetime_likes=0)
                    db.add(stat)
    
                # Lock the active score into the permanent vault
                stat.lifetime_likes += old_semester_likes
        db.flush()
        # Purge attachments from S3/MinIO & DB for assignments in oldest semester
        old_assignments = db.query(DBAssignment).filter(DBAssignment.semester_code == oldest_sem.code).all()
        for ass in old_assignments:
            for att in ass.attachments:
                try:
                    s3_client.delete_object(Bucket=BUCKET_NAME, Key=att.object_name)
                except Exception:
                    pass
                db.delete(att)
            db.delete(ass)

        # Delete oldest semester entry
        db.delete(oldest_sem)
        db.flush()

    # Shift position 1 -> position 2, and position 0 -> position 1
    prev_sem = db.query(DBSemester).filter(DBSemester.position == 1).first()
    if prev_sem:
        prev_sem.position = 2

    curr_sem = db.query(DBSemester).filter(DBSemester.position == 0).first()
    if curr_sem:
        curr_sem.position = 1
        curr_sem.is_active = False

    # Create new current semester (position 0)
    new_sem = DBSemester(
        code=payload.new_semester_code,
        name=payload.new_semester_name,
        term=payload.term,
        year=payload.year,
        position=0,
        is_active=True
    )
    db.add(new_sem)
    db.commit()

    return {"status": "success", "message": f"Advanced to {payload.new_semester_name}"}

# ==========================================
# STUDY TAB (owner-only, see STUDY_TAB_OWNER_ONLY)
# ==========================================
STUDY_STAGES = ["watch", "map", "solve", "mix"]
STUDY_CONFIDENCE = ["behind", "ok", "confident"]

# Seed for the owner's first load: winter 2026-27 courses, exam dates,
# syllabus topics and positions as of 2026-12-28. Only seeded when the
# user has no study courses yet; never overwrites existing data.
STUDY_SEED = [
    {"code": "1040215", "name": "פונקציות מרוכבות א׳", "label": "Complex", "exam_date": "2027-02-04",
     "confidence": "behind", "stage": "solve", "resources": "Good recordings on Panopto; decent notes/book",
     "current_position": "Studied up to harmonic functions & choosing a branch; differentiation/integration practice needed",
     "next_action": "Solve block: differentiation (Cauchy-Riemann, branches) + start complex integration",
     "topics": ["מספרים מרוכבים, טופולוגיה במישור, גבול ורציפות", "נגזרות, אנליטיות ומשוואות קושי–רימן",
                "פונקציות הרמוניות ופונקציות אלמנטריות", "ענפים, פונקציות רב־ערכיות והעתקות קונפורמיות",
                "אינטגרציה מרוכבת ומסילות", "משפט קושי ונוסחת האינטגרל של קושי",
                "משפט מוררה, משפט ליוביל ועקרון המקסימום", "סדרות וטורי פונקציות, התכנסות במידה שווה",
                "טורי חזקות ומשפט טיילור", "טורי לורן, נקודות סינגולריות ואפסים",
                "משפט השארית וחישוב אינטגרלים ממשיים", "התמרת Z ושימושיה"],
     "watch_done": 4},
    {"code": "1040220", "name": "מד״ח ת׳", "label": "PDE", "exam_date": "2027-02-08",
     "confidence": "behind", "stage": "solve", "resources": "Good recordings on Panopto; decent notes/book",
     "current_position": "Beginning of topic 4 (2nd-order classification/canonical forms); basic techniques understood, application practice needed",
     "next_action": "Solve block: characteristics + canonical forms practice, then wave equation",
     "topics": ["מושגי יסוד, מיון משוואות ופתרון ממשוואות רגילות", "משוואות מסדר ראשון ושיטת האופיינים",
                "קיום ויחידות למשוואות מסדר ראשון", "משוואות ליניאריות מסדר שני, מיון וצורות קנוניות",
                "משוואת הגלים: פתרון כללי ונוסחת דלמבר", "משוואת הגלים: מיתר חצי־אינסופי, סימטריה ושימור",
                "בעיות בקטע סופי והפרדת משתנים", "בדיקת רציפות נגזרות, אינטגרל אנרגיה ויחידות",
                "משוואות לפלס ופואסון וזהויות גרין", "עקרון המקסימום ומשפט הערך הממוצע",
                "הפרדת משתנים בקואורדינטות קרטזיות ופולריות", "קירוב בעיות מד״ח בשיטת ההפרשים הסופיים"],
     "watch_done": 4, "solve_done": 3},
    {"code": "0440268", "name": "מבוא למבני נתונים ואלגוריתמים", "label": "Algorithms", "exam_date": "2027-02-11",
     "confidence": "confident", "stage": "solve", "resources": "Decent notes/book",
     "current_position": "Solid up to Union-Find; refresh needed from week 8 (BFS/DFS onward)",
     "next_action": "Refresh block: BFS/DFS problem set",
     "topics": ["מבוא לאלגוריתמים וניתוח סיבוכיות", "מיון: Merge Sort ו־Heap Sort", "מיון: Quicksort",
                "מינימום/מקסימום וחסמים תחתונים למיון", "מיון בזמן ליניארי וחיפוש", "מבנה הנתונים Union-Find",
                "מבוא לתורת הגרפים ו־BFS", "אלגוריתם DFS ויישומיו", "עצי פורש מינימום (MST)",
                "חיפוש מסלולים קלים ביותר", "עצי חיפוש בינאריים", "טבלאות גיבוב (Hash Tables)"],
     "watch_done": 12, "solve_done": 6},
    {"code": "1040034", "name": "מבוא להסתברות ח׳", "label": "Probability", "exam_date": "2027-02-15",
     "confidence": "behind", "stage": "solve", "resources": "Decent notes/book; lean on notes + solving",
     "current_position": "Between topics 2-3: discrete distributions (Binomial etc.) idea-level only",
     "next_action": "Map+Solve: discrete distributions table (Binomial/Geometric/Poisson/Hypergeometric) with problems",
     "topics": ["מרחב הסתברות, הסתברות מותנית ונוסחת ההסתברות השלמה", "נוסחת בייס, אי־תלות ומשתנים מקריים בדידים",
                "התפלגויות בדידות: בינומית, גיאומטרית, פואסון והיפרגיאומטרית",
                "משתנים רציפים ופונקציות צפיפות: אחידה, מעריכית, גמא ונורמלית",
                "פונקציית התפלגות, משתנים מעורבים ותערובות", "פונקציה של משתנה מקרי וסימולציה",
                "תוחלת ותכונותיה, תוחלת של פונקציה", "שונות, מומנטים ואי־שוויונות צ׳בישב וינסן",
                "פונקציה יוצרת מומנטים ופונקציה אופיינית",
                "וקטור מקרי: התפלגות וצפיפות משותפות ושוליות, אי־תלות",
                "תוחלת מותנית והחלקה (smoothing)", "טרנספורמציות, קונוולוציה, קווריאנס ומקדם מתאם",
                "התפלגות גאוסית רב־ממדית ומטריצת קווריאנס", "חוק המספרים הגדולים החלש ומשפט הגבול המרכזי"],
     "watch_done": 2},
    {"code": "1140101", "name": "מכניקה אנליטית", "label": "Mechanics", "exam_date": "2027-02-24",
     "confidence": "behind", "stage": "solve", "resources": "Good recordings on YouTube; decent notes/book",
     "current_position": "Knows up to small oscillations (refresher needed there)",
     "next_action": "Refresher solve block: small oscillations, then rigid body",
     "topics": ["מכניקה לגראנז׳ית: לגראנז׳יאן ופעולה", "עקרון הווריאציה והפעולה האקסטרמלית",
                "אילוצים הולונומיים וכופלי לגראנז׳", "סימטריות ומשפט נתר", "שימור אנרגיה ותנע",
                "בעיית שני הגופים", "פוטנציאל מרכזי ובעיית קפלר", "תנודות קטנות",
                "גוף קשיח וזוויות אוילר", "משוואות אוילר וסביבונים", "דינמיקה המילטונית",
                "אינטגרביליות וכאוס"],
     "watch_done": 8, "map_done": 7, "solve_done": 7},
    {"code": "0440105", "name": "תורת המעגלים החשמליים", "label": "Circuits", "exam_date": "2027-02-28",
     "confidence": "behind", "stage": "watch", "resources": "Good recordings on Panopto; decent notes/book",
     "current_position": "Up to week 9, missing weeks 5 (Op-Amps) and 7 (logic circuits); sometimes shaky on KCL/KVL",
     "next_action": "Watch week 5 Op-Amps, then week 7; KCL/KVL smoothing when it comes up",
     "topics": ["מבוא, מושגי יסוד, חוקי KCL/KVL ומעגלי התנגדות", "מקורות מעשיים, המרת מקורות ושיטת מתחי צמתים",
                "משפטי רשת: סופרפוזיציה, תבנין ונורטון", "מעגלים לא־ליניאריים, ליניאריזציה ואות קטן",
                "מגברי שרת (Op-Amps)", "קבלים, סלילים ותופעות מעבר מסדר ראשון (RC/RL)",
                "מעגלים לוגיים, מודל RC והספק במעגלים ספרתיים", "תופעות מעבר מסדר שני (RLC)",
                "הספקים במעבר ומבוא לממירי DC-to-DC", "משטר סינוסי מתמיד: פאזורים ועכבות",
                "פונקציות תמסורת ומסנני LPF/HPF", "מעגלי תהודה, רוחב סרט ומקדם טיב",
                "צימוד השראתי ושנאים אידיאליים"],
     "watch_done_topics": [0, 1, 2, 3, 5, 7, 8]},
]


def _seed_study_courses(db: Session, user_id: int):
    for i, seed in enumerate(STUDY_SEED):
        course = DBStudyCourse(
            user_id=user_id, code=seed["code"], name=seed["name"], label=seed["label"],
            exam_date=seed["exam_date"], confidence=seed["confidence"], stage=seed["stage"],
            resources=seed["resources"], current_position=seed["current_position"],
            next_action=seed["next_action"], sort_order=i)
        db.add(course)
        db.flush()
        watch_idx = seed.get("watch_done_topics")
        for j, title in enumerate(seed["topics"]):
            db.add(DBStudyTopic(
                course_id=course.id, title=title, sort_order=j,
                watch=(j in watch_idx) if watch_idx is not None else j < seed.get("watch_done", 0),
                map=j < seed.get("map_done", 0),
                solve=j < seed.get("solve_done", 0),
                mix=False))
    db.commit()


def _study_course_out(db: Session, course: DBStudyCourse):
    topics = (db.query(DBStudyTopic).filter(DBStudyTopic.course_id == course.id)
              .order_by(DBStudyTopic.sort_order, DBStudyTopic.id).all())
    last = (db.query(DBStudySession).filter(DBStudySession.course_id == course.id)
            .order_by(DBStudySession.created_at.desc()).first())
    return {
        "id": course.id, "code": course.code, "name": course.name, "label": course.label,
        "exam_date": course.exam_date, "confidence": course.confidence,
        "current_position": course.current_position or "", "next_action": course.next_action or "",
        "stage": course.stage, "resources": course.resources or "",
        "last_session_at": last.created_at.isoformat() if last and last.created_at else None,
        "topics": [{"id": t.id, "title": t.title, "watch": bool(t.watch), "map": bool(t.map),
                    "solve": bool(t.solve), "mix": bool(t.mix)} for t in topics],
    }


def _get_owned_study_course(db: Session, user_id: int, course_id: int):
    course = (db.query(DBStudyCourse)
              .filter(DBStudyCourse.id == course_id, DBStudyCourse.user_id == user_id).first())
    if not course:
        raise HTTPException(status_code=404, detail="Study course not found")
    return course


@app.get("/api/v2/study/state")
def get_study_state(current_user: dict = Depends(get_study_user), db: Session = Depends(get_db)):
    courses = (db.query(DBStudyCourse).filter(DBStudyCourse.user_id == current_user["id"])
               .order_by(DBStudyCourse.sort_order, DBStudyCourse.id).all())
    if not courses:
        _seed_study_courses(db, current_user["id"])
        courses = (db.query(DBStudyCourse).filter(DBStudyCourse.user_id == current_user["id"])
                   .order_by(DBStudyCourse.sort_order, DBStudyCourse.id).all())
    sessions = (db.query(DBStudySession).filter(DBStudySession.user_id == current_user["id"])
                .order_by(DBStudySession.created_at.desc()).limit(30).all())
    return {
        "courses": [_study_course_out(db, c) for c in courses],
        "sessions": [{"id": s.id, "course_id": s.course_id, "stage": s.stage, "minutes": s.minutes,
                      "note": s.note or "",
                      "created_at": s.created_at.isoformat() if s.created_at else None}
                     for s in sessions],
    }


@app.post("/api/v2/study/courses")
def create_study_course(payload: StudyCourseCreate, current_user: dict = Depends(get_study_user),
                        db: Session = Depends(get_db)):
    if payload.confidence not in STUDY_CONFIDENCE or payload.stage not in STUDY_STAGES:
        raise HTTPException(status_code=400, detail="Invalid confidence or stage")
    count = db.query(DBStudyCourse).filter(DBStudyCourse.user_id == current_user["id"]).count()
    course = DBStudyCourse(user_id=current_user["id"], code=payload.code.strip(), name=payload.name.strip(),
                           label=payload.label, exam_date=payload.exam_date,
                           confidence=payload.confidence, current_position=payload.current_position,
                           next_action=payload.next_action, stage=payload.stage,
                           resources=payload.resources, sort_order=count)
    db.add(course)
    db.commit()
    db.refresh(course)
    return _study_course_out(db, course)


@app.put("/api/v2/study/courses/{course_id}")
def update_study_course(course_id: int, payload: StudyCourseUpdate,
                        current_user: dict = Depends(get_study_user), db: Session = Depends(get_db)):
    course = _get_owned_study_course(db, current_user["id"], course_id)
    data = payload.dict(exclude_unset=True)
    if "confidence" in data and data["confidence"] not in STUDY_CONFIDENCE:
        raise HTTPException(status_code=400, detail="Invalid confidence")
    if "stage" in data and data["stage"] not in STUDY_STAGES:
        raise HTTPException(status_code=400, detail="Invalid stage")
    for field, value in data.items():
        setattr(course, field, value)
    db.commit()
    db.refresh(course)
    return _study_course_out(db, course)


@app.delete("/api/v2/study/courses/{course_id}")
def delete_study_course(course_id: int, current_user: dict = Depends(get_study_user),
                        db: Session = Depends(get_db)):
    course = _get_owned_study_course(db, current_user["id"], course_id)
    db.delete(course)
    db.commit()
    return {"ok": True}


@app.post("/api/v2/study/courses/{course_id}/topics")
def add_study_topic(course_id: int, payload: StudyTopicCreate,
                    current_user: dict = Depends(get_study_user), db: Session = Depends(get_db)):
    course = _get_owned_study_course(db, current_user["id"], course_id)
    count = db.query(DBStudyTopic).filter(DBStudyTopic.course_id == course.id).count()
    topic = DBStudyTopic(course_id=course.id, title=payload.title.strip(), sort_order=count)
    db.add(topic)
    db.commit()
    db.refresh(topic)
    return {"id": topic.id, "title": topic.title, "watch": False, "map": False,
            "solve": False, "mix": False}


@app.put("/api/v2/study/topics/{topic_id}")
def toggle_study_topic(topic_id: int, payload: StudyTopicToggle,
                       current_user: dict = Depends(get_study_user), db: Session = Depends(get_db)):
    if payload.stage not in STUDY_STAGES:
        raise HTTPException(status_code=400, detail="Invalid stage")
    topic = (db.query(DBStudyTopic).join(DBStudyCourse, DBStudyTopic.course_id == DBStudyCourse.id)
             .filter(DBStudyTopic.id == topic_id, DBStudyCourse.user_id == current_user["id"]).first())
    if not topic:
        raise HTTPException(status_code=404, detail="Study topic not found")
    setattr(topic, payload.stage, payload.done)
    db.commit()
    return {"id": topic.id, "title": topic.title, "watch": bool(topic.watch), "map": bool(topic.map),
            "solve": bool(topic.solve), "mix": bool(topic.mix)}


@app.delete("/api/v2/study/topics/{topic_id}")
def delete_study_topic(topic_id: int, current_user: dict = Depends(get_study_user),
                       db: Session = Depends(get_db)):
    topic = (db.query(DBStudyTopic).join(DBStudyCourse, DBStudyTopic.course_id == DBStudyCourse.id)
             .filter(DBStudyTopic.id == topic_id, DBStudyCourse.user_id == current_user["id"]).first())
    if not topic:
        raise HTTPException(status_code=404, detail="Study topic not found")
    db.delete(topic)
    db.commit()
    return {"ok": True}


@app.post("/api/v2/study/sessions")
def log_study_session(payload: StudySessionCreate, current_user: dict = Depends(get_study_user),
                      db: Session = Depends(get_db)):
    if payload.stage not in STUDY_STAGES:
        raise HTTPException(status_code=400, detail="Invalid stage")
    if payload.minutes < 0 or payload.minutes > 24 * 60:
        raise HTTPException(status_code=400, detail="Invalid minutes")
    course = _get_owned_study_course(db, current_user["id"], payload.course_id)
    session = DBStudySession(user_id=current_user["id"], course_id=course.id, stage=payload.stage,
                             minutes=payload.minutes, note=payload.note.strip())
    db.add(session)
    if payload.next_action is not None:
        course.next_action = payload.next_action
    if payload.next_stage in STUDY_STAGES:
        course.stage = payload.next_stage
    db.commit()
    db.refresh(session)
    return {"id": session.id, "course_id": session.course_id, "stage": session.stage,
            "minutes": session.minutes, "note": session.note or "",
            "created_at": session.created_at.isoformat() if session.created_at else None}


@app.delete("/api/v2/study/sessions/{session_id}")
def delete_study_session(session_id: int, current_user: dict = Depends(get_study_user),
                         db: Session = Depends(get_db)):
    session = (db.query(DBStudySession)
               .filter(DBStudySession.id == session_id,
                       DBStudySession.user_id == current_user["id"]).first())
    if not session:
        raise HTTPException(status_code=404, detail="Study session not found")
    db.delete(session)
    db.commit()
    return {"ok": True}
