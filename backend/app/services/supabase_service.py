# Module docstring describing the local-first SQLAlchemy-backed database service layer and fallback behavior
"""Database Service Layer – local-first, SQLAlchemy-backed.

When USE_SUPABASE=false (default) every method writes/reads directly via the
SQLAlchemy ORM (local PostgreSQL or SQLite).

When USE_SUPABASE=true the Supabase PostgREST client is attempted first, with
an automatic SQLAlchemy fallback on any error (unchanged behaviour).

Storage: Supabase Storage is replaced by local filesystem storage under
settings.UPLOADS_DIR.  Files are served via the FastAPI static-files mount or
directly from disk.
"""

# Import operating system module for path resolution and directory management
import os
# Import uuid module for generating random unique identifiers
import uuid
# Import mimetypes module to guess file content-type from file extensions
import mimetypes
# Import datetime and timezone classes for UTC timestamp creation
from datetime import datetime, timezone
# Import typing utilities for generic types, dictionaries, lists, and optional values
from typing import Any, Dict, List, Optional

# Import global application configuration settings
from app.core.config import settings
# Import structured system logger
from app.core.logging import logger
# Import FERPA encryption cipher for PII protection
from app.core.security import ferpa_cipher
# Import SQLAlchemy session factory for database connection acquisition
from app.core.database import SessionLocal
# Import Course database model
from app.models.course import Course
# Import Instructor database model
from app.models.instructor import Instructor
# Import Submission database model
from app.models.submission import Submission
# Import Rubric and RubricCriterion database models
from app.models.rubric import Rubric, RubricCriterion
# Import DraftGrade database model
from app.models.draft_grade import DraftGrade
# Import AuditLog database model
from app.models.audit_log import AuditLog
# Import SimilarityMatch database model
from app.models.similarity_match import SimilarityMatch

# Import optional Supabase client (no-op stub when USE_SUPABASE=false)
from app.core.supabase import supabase as _sb

# Resolve absolute path for uploads directory using environment variable or config setting
_UPLOADS_DIR: str = os.path.abspath(
    os.environ.get("UPLOADS_DIR", settings.UPLOADS_DIR)
)
# Ensure the uploads directory exists on the filesystem
os.makedirs(_UPLOADS_DIR, exist_ok=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Helper function converting an ORM Submission model instance to a JSON-compatible dictionary
def _sub_to_dict(s: Submission) -> Dict[str, Any]:
    # Construct dictionary containing submission attributes with decrypted PII and formatted dates
    return {
        # Unique submission identifier
        "id": s.id,
        # Assignment identifier
        "assignment_id": s.assignment_id,
        # Decrypted student full name
        "student_name": s.student_name,
        # Decrypted student roll number
        "student_roll": s.student_roll,
        # Decrypted student email address
        "student_email": s.student_email,
        # Original uploaded file name
        "file_name": s.file_name,
        # Local disk file path
        "file_path": s.file_path,
        # Public or static URL to the uploaded file
        "file_url": s.file_url,
        # Extracted plain text content
        "extracted_text": s.extracted_text,
        # Raw file content text
        "file_content": s.file_content,
        # Primary document content
        "content": s.content,
        # Plagiarism similarity percentage score
        "similarity_score": s.similarity_score,
        # AI-generated content probability percentage
        "ai_content_probability": s.ai_content_probability,
        # Public web plagiarism score or fallback default to 0.0
        "web_plagiarism_score": getattr(s, "web_plagiarism_score", 0.0),
        # Matched web sources list or fallback to empty list
        "web_sources": getattr(s, "web_sources", []),
        # Workflow status of the submission
        "status": s.status,
        # ISO-formatted creation timestamp string or None
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


# Class providing unified data operations backed primarily by SQLAlchemy with optional Supabase fallback
class SupabaseService:
    # Class docstring explaining dual architecture
    """Unified data service – SQLAlchemy primary, optional Supabase secondary."""

    # Initializer capturing client reference
    def __init__(self):
        # Store database client reference
        self.client = _sb

    # =========================================================================
    # Courses
    # =========================================================================

    # Method to query courses matching an optional search term
    def get_courses(self, search: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch active courses directly from PostgreSQL via SQLAlchemy."""
        db = SessionLocal()
        try:
            q = db.query(Course).filter(Course.deleted_at.is_(None))
            if search:
                pattern = f"%{search}%"
                q = q.filter(Course.name.ilike(pattern) | Course.code.ilike(pattern))
            return [
                {
                    "id": c.id,
                    "name": c.name,
                    "code": c.code,
                    "section": c.section,
                    "tone": c.tone,
                    "students_count": c.students_count,
                    "instructor_id": c.instructor_id,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                }
                for c in q.all()
            ]
        finally:
            db.close()

    # Method to retrieve a single course by its unique identifier
    def get_course_by_id(self, course_id: str) -> Optional[Dict[str, Any]]:
        db = SessionLocal()
        try:
            c = db.query(Course).filter(Course.id == course_id, Course.deleted_at.is_(None)).first()
            if c:
                return {
                    "id": c.id,
                    "name": c.name,
                    "code": c.code,
                    "section": c.section,
                    "tone": c.tone,
                    "students_count": c.students_count,
                    "instructor_id": c.instructor_id,
                }
            return None
        finally:
            db.close()

    # =========================================================================
    # Instructors
    # =========================================================================

    def get_instructor_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        db = SessionLocal()
        try:
            inst = db.query(Instructor).filter(Instructor.email == email).first()
            if inst:
                return {
                    "id": inst.id,
                    "name": inst.name,
                    "email": inst.email,
                    "role": inst.role,
                    "hashed_password": inst.hashed_password,
                    "preferences": inst.preferences or {},
                }
            return None
        finally:
            db.close()

    # =========================================================================
    # Submissions
    # =========================================================================

    def get_submissions(
        self, assignment_id: str, status: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        db = SessionLocal()
        try:
            q = db.query(Submission).filter(
                Submission.assignment_id == assignment_id,
                Submission.deleted_at.is_(None),
            )
            if status:
                q = q.filter(Submission.status == status)
            return [_sub_to_dict(s) for s in q.all()]
        finally:
            db.close()

    def get_submission_by_id(self, submission_id: str) -> Optional[Dict[str, Any]]:
        db = SessionLocal()
        try:
            s = db.query(Submission).filter(
                Submission.id == submission_id,
                Submission.deleted_at.is_(None),
            ).first()
            return _sub_to_dict(s) if s else None
        finally:
            db.close()

    def get_peer_submissions(
        self, assignment_id: str, exclude_submission_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        db = SessionLocal()
        try:
            q = db.query(Submission).filter(
                Submission.assignment_id == assignment_id,
                Submission.deleted_at.is_(None),
            )
            if exclude_submission_id:
                q = q.filter(Submission.id != exclude_submission_id)
            return [
                {
                    "id": s.id,
                    "assignment_id": s.assignment_id,
                    "student_name": s.student_name,
                    "student_roll": s.student_roll,
                    "extracted_text": s.extracted_text or s.file_content or "",
                    "file_name": s.file_name,
                }
                for s in q.all()
            ]
        finally:
            db.close()

    def create_submission(
        self,
        assignment_id: str,
        student_name: str,
        student_roll: str,
        file_name: str,
        file_path: Optional[str] = None,
        extracted_text: Optional[str] = None,
        student_email: Optional[str] = None,
        file_url: Optional[str] = None,
        content: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a student submission with FERPA-encrypted PII."""
        sub_id = f"sub_{uuid.uuid4().hex[:12]}"
        enc_name = ferpa_cipher.encrypt(student_name)
        enc_roll = ferpa_cipher.encrypt(student_roll)
        enc_email = ferpa_cipher.encrypt(student_email) if student_email else None
        stored_content = content or extracted_text or ""

        db = SessionLocal()
        try:
            sub = Submission(
                id=sub_id,
                assignment_id=assignment_id,
                student_name_encrypted=enc_name,
                student_roll_encrypted=enc_roll,
                student_email_encrypted=enc_email,
                file_name=file_name,
                file_path=file_path,
                file_url=file_url,
                extracted_text=extracted_text,
                content=stored_content,
                file_content=stored_content,
                status="pending",
                similarity_score=None,
                ai_content_probability=None,
                web_plagiarism_score=None,
                web_sources=[],
            )
            db.add(sub)
            db.commit()

            return {
                "id": sub_id,
                "assignment_id": assignment_id,
                "student_name": student_name,
                "student_roll": student_roll,
                "file_name": file_name,
                "status": "pending",
            }
        finally:
            db.close()

    # =========================================================================
    # Local File Storage  (replaces Supabase Storage)
    # =========================================================================

    # Method to save uploaded file bytes to local disk storage with optional cloud mirror
    def upload_file_to_storage(
        self,
        # Raw file byte content
        file_bytes: bytes,
        # Original uploaded file name
        file_name: str,
        # Unique identifier of the assignment
        assignment_id: str,
        # Storage bucket name, defaulting to submissions
        bucket_name: str = "submissions",
        # Optional explicit MIME content type string
        content_type: Optional[str] = None,
    # Return relative URL string or None on failure
    ) -> Optional[str]:
        # Method docstring describing local storage behavior and fallback
        """Save file to local disk under UPLOADS_DIR/<assignment_id>/.

        Returns a relative URL path that the FastAPI static mount can serve.
        Falls back to Supabase Storage if USE_SUPABASE=true.
        """
        # Clean file basename stripping directory traversal characters
        clean_name = os.path.basename(file_name)
        # Generate 8-character unique hexadecimal prefix to prevent collisions
        uid_prefix = uuid.uuid4().hex[:8]
        # Construct assignment-specific destination subdirectory path
        dest_dir = os.path.join(_UPLOADS_DIR, assignment_id)
        # Ensure destination subdirectory exists
        os.makedirs(dest_dir, exist_ok=True)
        # Construct absolute path for the saved file on local disk
        dest_path = os.path.join(dest_dir, f"{uid_prefix}_{clean_name}")

        # Attempt to write bytes to local file
        try:
            # Open target file path in binary write mode
            with open(dest_path, "wb") as fh:
                # Write file bytes to disk
                fh.write(file_bytes)
            # Construct relative URL served by FastAPI static file mount
            rel_url = f"/uploads/{assignment_id}/{uid_prefix}_{clean_name}"
            # Log successful file save
            logger.info(f"Saved {clean_name} → {dest_path}")

            # Best-effort mirror to Supabase cloud storage if enabled
            if settings.USE_SUPABASE:
                # Wrap cloud upload in try-except block
                try:
                    # Guess MIME content type from clean filename
                    ct, _ = mimetypes.guess_type(clean_name)
                    # Upload file to Supabase storage bucket
                    self.client.storage.from_(bucket_name).upload(
                        path=f"{assignment_id}/{uid_prefix}_{clean_name}",
                        file=file_bytes,
                        file_options={"content-type": ct or "application/octet-stream", "upsert": "true"},
                    )
                # Catch and log cloud upload errors
                except Exception as exc:
                    # Log debug message
                    logger.debug(f"Supabase storage mirror: {exc}")

            # Return static relative URL
            return rel_url
        # Catch and log local write errors
        except Exception as exc:
            # Log error details
            logger.error(f"Local storage upload failed for {file_name}: {exc}")
            # Return None on failure
            return None

    # Method to retrieve raw file bytes from local disk, dev server HTTP, or cloud storage
    def download_file_from_storage(
        self,
        # URL or filesystem path to the file
        file_url_or_path: str,
        # Storage bucket name, defaulting to submissions
        bucket_name: str = "submissions",
    # Return file bytes or None if retrieval fails
    ) -> Optional[bytes]:
        # Method docstring describing multi-tier download resolution
        """Download file from local disk or Supabase Storage."""
        # Return None if path or URL is empty
        if not file_url_or_path:
            # Return None
            return None

        # 1. Try local disk first (relative /uploads/... or absolute path)
        local_candidate = file_url_or_path
        # Check if candidate path begins with relative /uploads/ URL prefix
        if isinstance(local_candidate, str) and local_candidate.startswith("/uploads/"):
            # Resolve to absolute local uploads path
            local_candidate = os.path.join(
                _UPLOADS_DIR, local_candidate[len("/uploads/"):]
            )
        # Check if local candidate is a regular file on disk
        if os.path.isfile(local_candidate):
            # Attempt to read file bytes
            try:
                # Open local file in binary read mode
                with open(local_candidate, "rb") as fh:
                    # Return read bytes
                    return fh.read()
            # Catch local file reading errors
            except Exception as exc:
                # Log warning with error details
                logger.warning(f"Local file read error: {exc}")

        # 2. Try HTTP download (works for both Supabase public URLs and local dev server)
        if isinstance(file_url_or_path, str) and file_url_or_path.startswith("http"):
            # Attempt HTTP GET request
            try:
                # Import HTTP client library
                import httpx
                # Fetch remote URL with 15 second timeout
                resp = httpx.get(file_url_or_path, timeout=15.0)
                # Check for successful HTTP status code
                if resp.status_code == 200:
                    # Return response binary content
                    return resp.content
            # Catch HTTP connection errors
            except Exception as exc:
                # Log warning with error details
                logger.warning(f"HTTP download failed: {exc}")

        # 3. Try Supabase Storage if enabled
        if settings.USE_SUPABASE:
            # Wrap cloud storage download in try-except block
            try:
                # Extract bucket-relative storage path from URL
                storage_path = file_url_or_path.split(f"/storage/v1/object/public/{bucket_name}/")[-1]
                # Download bytes from Supabase storage bucket
                return self.client.storage.from_(bucket_name).download(storage_path)
            # Catch cloud download errors
            except Exception as exc:
                # Log debug message
                logger.debug(f"Supabase storage download: {exc}")

        # Return None if file could not be retrieved from any source
        return None

    def delete_file_from_storage(
        self,
        file_url_or_path: Optional[str],
        bucket_name: str = "submissions",
    ) -> bool:
        """Delete an uploaded file from local disk and Supabase Storage."""
        if not file_url_or_path:
            return False

        deleted_any = False

        # 1. Delete from local disk if it exists
        local_candidate = file_url_or_path
        if isinstance(local_candidate, str) and local_candidate.startswith("/uploads/"):
            local_candidate = os.path.join(_UPLOADS_DIR, local_candidate[len("/uploads/"):])
        if isinstance(local_candidate, str) and os.path.isfile(local_candidate):
            try:
                os.remove(local_candidate)
                deleted_any = True
                logger.info(f"Deleted local storage file: {local_candidate}")
            except Exception as exc:
                logger.warning(f"Failed deleting local storage file {local_candidate}: {exc}")

        # 2. Delete from Supabase Storage if enabled
        if settings.USE_SUPABASE and getattr(self, "client", None):
            try:
                storage_path = None
                if isinstance(file_url_or_path, str):
                    marker = f"/storage/v1/object/public/{bucket_name}/"
                    if marker in file_url_or_path:
                        storage_path = file_url_or_path.split(marker, 1)[-1]
                    elif file_url_or_path.startswith("/uploads/"):
                        storage_path = file_url_or_path[len("/uploads/"):]
                    elif not file_url_or_path.startswith(("http", "memory://")):
                        # Local disk path e.g. .../uploads/<assignment_id>/<filename>
                        norm = file_url_or_path.replace("\\", "/")
                        if "/uploads/" in norm:
                            storage_path = norm.split("/uploads/", 1)[-1]
                if storage_path:
                    self.client.storage.from_(bucket_name).remove([storage_path])
                    deleted_any = True
                    logger.info(f"Deleted Supabase storage object: {bucket_name}/{storage_path}")
            except Exception as exc:
                logger.debug(f"Supabase storage delete notice for {file_url_or_path}: {exc}")

        return deleted_any

    # =========================================================================
    # Assignment Details
    # =========================================================================

    # Method to fetch assignment details including associated rubric
    def get_assignment_details(self, assignment_id: str) -> Optional[Dict[str, Any]]:
        db = SessionLocal()
        try:
            from app.models.assignment import Assignment
            a = db.query(Assignment).filter(
                Assignment.id == assignment_id,
                Assignment.deleted_at.is_(None),
            ).first()
            if a:
                return {
                    "id": a.id,
                    "course_id": a.course_id,
                    "title": a.title,
                    "description": a.description,
                    "max_score": a.max_score,
                    "rubric_id": a.rubric_id,
                    "reference_assignment_text": a.reference_assignment_text,
                }
            return None
        finally:
            db.close()

    # =========================================================================
    # Evaluation Results
    # =========================================================================

    def save_evaluation_results(
        self,
        submission_id: str,
        overall_score: float,
        similarity_score: Optional[float],
        ai_content_probability: Optional[float],
        web_plagiarism_score: Optional[float],
        web_sources: List[Dict[str, Any]],
        criteria_scores: List[Dict[str, Any]],
        ai_feedback: str,
        is_flagged: bool,
    ) -> bool:
        status = "flagged" if is_flagged else "graded"
        db = SessionLocal()
        try:
            sub = db.query(Submission).filter(Submission.id == submission_id).first()
            if sub:
                sub.similarity_score = similarity_score
                sub.ai_content_probability = ai_content_probability
                sub.web_plagiarism_score = web_plagiarism_score
                sub.web_sources = web_sources
                sub.status = status
                sub.updated_at = datetime.now(timezone.utc)

            draft_id = f"draft_{submission_id}"
            existing_draft = db.query(DraftGrade).filter(DraftGrade.submission_id == submission_id).first()
            if existing_draft:
                existing_draft.suggested_score = overall_score
                existing_draft.criteria_scores = criteria_scores
                existing_draft.ai_feedback = ai_feedback
                existing_draft.status = "flagged" if is_flagged else "pending"
                existing_draft.ai_model = settings.GEMINI_MODEL
                existing_draft.updated_at = datetime.now(timezone.utc)
            else:
                new_draft = DraftGrade(
                    id=draft_id,
                    submission_id=submission_id,
                    suggested_score=overall_score,
                    criteria_scores=criteria_scores,
                    ai_feedback=ai_feedback,
                    status="flagged" if is_flagged else "pending",
                    ai_model=settings.GEMINI_MODEL,
                )
                db.add(new_draft)

            db.commit()
            return True
        except Exception as exc:
            db.rollback()
            logger.error(f"Failed to save evaluation results for {submission_id}: {exc}")
            return False
        finally:
            db.close()

    # =========================================================================
    # Rubrics
    # =========================================================================

    def get_rubric(self, rubric_id: str) -> Optional[Dict[str, Any]]:
        from app.services.rubric_utils import compute_rubric_total_marks, get_criterion_max_points
        db = SessionLocal()
        try:
            r = db.query(Rubric).filter(Rubric.id == rubric_id, Rubric.deleted_at.is_(None)).first()
            if r:
                total = compute_rubric_total_marks(r) or 0.0
                return {
                    "id": r.id,
                    "title": r.title or r.name,
                    "name": r.name or r.title,
                    "course_id": r.course_id,
                    "total_marks": total,
                    "total_max_score": total,
                    "criteria": [
                        {
                            "id": c.id,
                            "name": c.criterion_name or c.name,
                            "criterion_name": c.criterion_name or c.name,
                            "description": c.description,
                            "weight": c.weight,
                            "max_points": get_criterion_max_points(c),
                            "max_score": get_criterion_max_points(c),
                            "order_index": c.order_index,
                            "levels": c.levels or [],
                        }
                        for c in r.criteria
                    ],
                }
            return None
        finally:
            db.close()

    # =========================================================================
    # Draft Grades
    # =========================================================================

    def get_draft_grade(self, submission_id: str) -> Optional[Dict[str, Any]]:
        db = SessionLocal()
        try:
            dg = db.query(DraftGrade).filter(DraftGrade.submission_id == submission_id).first()
            if dg:
                return {
                    "id": dg.id,
                    "submission_id": dg.submission_id,
                    "suggested_score": dg.suggested_score,
                    "final_score": dg.final_score,
                    "criteria_scores": dg.criteria_scores,
                    "ai_feedback": dg.ai_feedback,
                    "teacher_feedback": dg.teacher_feedback,
                    "status": dg.status,
                    "ai_model": dg.ai_model,
                    "approved_at": dg.approved_at.isoformat() if dg.approved_at else None,
                }
            return None
        finally:
            db.close()

    def upsert_draft_grade(self, draft_data: Dict[str, Any]) -> Dict[str, Any]:
        db = SessionLocal()
        try:
            sub_id = draft_data["submission_id"]
            existing = db.query(DraftGrade).filter(DraftGrade.submission_id == sub_id).first()
            if existing:
                for k, v in draft_data.items():
                    if hasattr(existing, k) and k != "id":
                        setattr(existing, k, v)
            else:
                allowed = {c.key for c in DraftGrade.__table__.columns}
                filtered = {k: v for k, v in draft_data.items() if k in allowed}
                db.add(DraftGrade(**filtered))
            db.commit()
            return draft_data
        finally:
            db.close()

    # =========================================================================
    # Audit Logs
    # =========================================================================

    def log_audit(
        self,
        actor_name: str,
        action: str,
        entity_type: str,
        entity_id: str,
        details: Optional[Dict[str, Any]] = None,
        actor_id: Optional[str] = None,
        ip_address: Optional[str] = None,
    ) -> Dict[str, Any]:
        log_id = f"audit_{uuid.uuid4().hex[:12]}"
        payload = {
            "id": log_id,
            "actor_id": actor_id,
            "actor_name": actor_name,
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "details": details or {},
            "ip_address": ip_address,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        db = SessionLocal()
        try:
            log_record = AuditLog(
                id=log_id,
                actor_id=actor_id,
                actor_name=actor_name,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                details=details or {},
                ip_address=ip_address,
            )
            db.add(log_record)
            db.commit()
            return payload
        except Exception as exc:
            logger.error(f"Audit log write failed: {exc}")
            return payload
        finally:
            db.close()


# Instantiate a global singleton instance of SupabaseService for application-wide use
supabase_service = SupabaseService()

