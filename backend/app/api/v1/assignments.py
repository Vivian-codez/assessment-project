# Module docstring explaining the assignment API endpoints for CRUD and synchronization
"""Assignment API endpoints."""

# Import uuid library for generating unique assignment and course identifiers
import uuid
# Import standard library modules for multi-format file and zip handling
import os
import io
import re
import json
import zipfile
import mimetypes
from datetime import datetime, timezone
# Import typing annotations for list, optional, dictionary, and any values
from typing import List, Optional, Dict, Any
# Import FastAPI routing constructs, dependency injection, HTTP exceptions, and upload constructs
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form, Body, Query
# Import SQLAlchemy Session type for database operations
from sqlalchemy.orm import Session

# Import dependency helper to obtain a database session
from app.core.database import get_db
# Import application settings configuration
from app.core.config import settings
# Import application logger for error and audit logging
from app.core.logging import logger
# Import Assignment and Rubric SQLAlchemy models
from app.models.assignment import Assignment
from app.models.rubric import Rubric
# Import shared rubric total marks helper
from app.services.rubric_utils import compute_rubric_total_marks
# Import Course SQLAlchemy model
from app.models.course import Course
# Import Student SQLAlchemy model
from app.models.student import Student
# Import Submission SQLAlchemy model
from app.models.submission import Submission
# Import DraftGrade SQLAlchemy model
from app.models.draft_grade import DraftGrade
# Import Instructor SQLAlchemy model and auth dependency
from app.models.instructor import Instructor
from app.api.v1.auth import get_current_instructor
# Import assignment request and response Pydantic schemas
from app.schemas.assignment import AssignmentCreate, AssignmentUpdate, AssignmentResponse
# Import PDF and document extraction service
from app.services.pdf_service import pdf_service
# Import Redis helpers for live progress streaming
from app.workers.evaluation_tasks import get_redis_client, update_assignment_progress

# Initialize API router with OpenAPI tag for assignment operations
router = APIRouter(tags=["Assignments"])


def _resolve_assignment_max_score(db: Session, assignment: Assignment) -> Assignment:
    """Ensure assignment.max_score reflects its linked rubric total marks when attached."""
    if assignment.rubric_id:
        rub = db.query(Rubric).filter(Rubric.id == assignment.rubric_id, Rubric.deleted_at.is_(None)).first()
        if rub:
            rubric_total = compute_rubric_total_marks(rub, fallback_max_score=assignment.max_score)
            if rubric_total is not None and rubric_total > 0:
                assignment.max_score = rubric_total
    return assignment


# Route handler to retrieve all assignments for a specified course
@router.get("/courses/{course_id}/assignments", response_model=List[AssignmentResponse])
def get_course_assignments(
    course_id: str,
    db: Session = Depends(get_db),
):
    """Retrieve all active (non-deleted) assignments for a specified course."""
    assignments = (
        db.query(Assignment)
        .filter(Assignment.course_id == course_id, Assignment.deleted_at.is_(None))
        .order_by(Assignment.created_at.desc())
        .all()
    )
    return [_resolve_assignment_max_score(db, a) for a in assignments]


# Route handler to retrieve all assignments or filter by course_id query parameter
@router.get("/assignments", response_model=List[AssignmentResponse])
def list_all_assignments(
    course_id: Optional[str] = Query(None, description="Optional course ID filter"),
    db: Session = Depends(get_db),
):
    """Retrieve all active assignments, optionally filtered by course_id query parameter."""
    if course_id:
        return get_course_assignments(course_id=course_id, db=db)
    assignments = (
        db.query(Assignment)
        .filter(Assignment.deleted_at.is_(None))
        .order_by(Assignment.created_at.desc())
        .all()
    )
    return [_resolve_assignment_max_score(db, a) for a in assignments]


# Helper function to persist assignment record in PostgreSQL via SQLAlchemy
def _persist_assignment_record(
    course: Course,
    payload: AssignmentCreate,
    db: Session,
) -> Assignment:
    """Internal helper to create assignment in PostgreSQL using rubric-derived max_score."""
    assign_id = f"assign_{uuid.uuid4().hex[:12]}"
    resolved_max_score = payload.max_score
    if payload.rubric_id:
        rub = db.query(Rubric).filter(Rubric.id == payload.rubric_id, Rubric.deleted_at.is_(None)).first()
        if rub:
            calc_max = compute_rubric_total_marks(rub, fallback_max_score=payload.max_score)
            if calc_max is not None and calc_max > 0:
                resolved_max_score = calc_max

    assignment = Assignment(
        id=assign_id,
        course_id=course.id,
        title=payload.title,
        description=payload.description,
        due_date=payload.due_date,
        max_score=resolved_max_score,
        rubric_id=payload.rubric_id,
        reference_assignment_text=payload.reference_assignment_text,
    )
    db.add(assignment)
    db.commit()
    db.refresh(assignment)
    return assignment


# Route handler to create an assignment under a specific course path
@router.post("/courses/{course_id}/assignments", response_model=AssignmentResponse)
def create_course_assignment(
    course_id: str,
    payload: AssignmentCreate,
    db: Session = Depends(get_db),
):
    """Create a new assignment under a course with reference assignment support."""
    course = db.query(Course).filter(Course.id == course_id, Course.deleted_at.is_(None)).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    return _persist_assignment_record(course=course, payload=payload, db=db)


# Direct assignment creation endpoint without course ID in path
@router.post("/assignments", response_model=AssignmentResponse)
def create_assignment_direct(
    payload: AssignmentCreate,
    db: Session = Depends(get_db),
):
    """Direct assignment creation endpoint (/api/v1/assignments).

    Accepts course_id in payload, defaulting to primary active course if not provided.
    """
    course_id = payload.course_id
    course = None
    if course_id:
        course = db.query(Course).filter(Course.id == course_id, Course.deleted_at.is_(None)).first()

    if not course:
        course = db.query(Course).filter(Course.deleted_at.is_(None)).first()
        if not course:
            course = Course(
                id=f"c_{uuid.uuid4().hex[:8]}",
                name="Data Structures",
                code="CS201",
                section="A",
                tone="lav",
            )
            db.add(course)
            db.commit()

    return _persist_assignment_record(course=course, payload=payload, db=db)


# Route handler to retrieve details for a specific assignment
@router.get("/assignments/{assignment_id}", response_model=AssignmentResponse)
def get_assignment_detail(
    assignment_id: str,
    db: Session = Depends(get_db),
):
    """Retrieve single active assignment details."""
    assignment = db.query(Assignment).filter(
        Assignment.id == assignment_id,
        Assignment.deleted_at.is_(None),
    ).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    return _resolve_assignment_max_score(db, assignment)


# Route handler to update an existing assignment
@router.put("/assignments/{assignment_id}", response_model=AssignmentResponse)
@router.patch("/assignments/{assignment_id}", response_model=AssignmentResponse)
def update_assignment(
    assignment_id: str,
    payload: AssignmentUpdate,
    db: Session = Depends(get_db),
):
    """Update assignment details, reference assignment text, or rubric."""
    assignment = db.query(Assignment).filter(
        Assignment.id == assignment_id,
        Assignment.deleted_at.is_(None),
    ).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")

    if payload.title is not None:
        assignment.title = payload.title
    if payload.description is not None:
        assignment.description = payload.description
    if payload.due_date is not None:
        assignment.due_date = payload.due_date
    if payload.max_score is not None:
        assignment.max_score = payload.max_score
    if payload.rubric_id is not None:
        assignment.rubric_id = payload.rubric_id or None
    if payload.reference_assignment_text is not None:
        assignment.reference_assignment_text = payload.reference_assignment_text

    # Always synchronize max_score from linked rubric when attached
    _resolve_assignment_max_score(db, assignment)

    db.commit()
    db.refresh(assignment)
    return assignment


# Route handler to delete an assignment and associated records
@router.delete("/assignments/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
@router.delete("/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_assignment(
    assignment_id: str,
    db: Session = Depends(get_db),
    current_instructor: Instructor = Depends(get_current_instructor),
):
    """Delete an assignment and cleanly cascade all its submissions, matches, and evaluations."""
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")

    course = db.query(Course).filter(Course.id == assignment.course_id).first()
    if (
        course
        and course.instructor_id
        and current_instructor
        and current_instructor.id
        and course.instructor_id != current_instructor.id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to delete this assignment.",
        )

    db.delete(assignment)
    db.commit()
    return None


# HTTP POST route handler auto-saving assignment drafts from the 4-step wizard
@router.post("/assignments/draft")
def auto_save_assignment_draft(
    # Request body payload containing draft parameters
    payload: Dict[str, Any] = Body(...),
    # Injected database session dependency
    db: Session = Depends(get_db),
    # Authenticated instructor dependency
    current_instructor: Instructor = Depends(get_current_instructor),
):
    # Route docstring describing draft auto-saving
    """Auto-saves assignment draft state during wizard progression with Draft status."""
    # Resolve assignment ID if existing draft
    assign_id = payload.get("id")
    # Resolve target course ID
    course_id = payload.get("course_id")

    # If course_id is missing, fallback to first available active course
    if not course_id:
        course = db.query(Course).filter(Course.deleted_at.is_(None)).first()
        course_id = course.id if course else "c_default"

    # Query for existing assignment draft if ID provided
    assignment = None
    if assign_id:
        assignment = db.query(Assignment).filter(Assignment.id == assign_id, Assignment.deleted_at.is_(None)).first()

    # If assignment draft exists, update its attributes
    if assignment:
        if "title" in payload:
            assignment.title = payload["title"] or "Untitled Assignment Draft"
        if "description" in payload:
            assignment.description = payload["description"]
        if "max_score" in payload and payload.get("max_score") is not None:
            assignment.max_score = float(payload.get("max_score"))
        if "rubric_id" in payload:
            assignment.rubric_id = payload["rubric_id"] or None
        if "reference_assignment_text" in payload:
            assignment.reference_assignment_text = payload["reference_assignment_text"]
        if "assignment_type" in payload:
            assignment.assignment_type = payload["assignment_type"]
        if "similarity_threshold" in payload:
            assignment.similarity_threshold = float(payload.get("similarity_threshold") or 70.0)
        if "starter_code" in payload:
            assignment.starter_code = payload["starter_code"]
        _resolve_assignment_max_score(db, assignment)
        # Ensure status is Draft
        if not assignment.status or assignment.status == "Draft":
            assignment.status = "Draft"
    else:
        # Create new draft assignment
        assign_id = assign_id or f"assign_{uuid.uuid4().hex[:12]}"
        assignment = Assignment(
            id=assign_id,
            course_id=course_id,
            title=payload.get("title") or "Untitled Assignment Draft",
            description=payload.get("description", ""),
            max_score=float(payload.get("max_score") or 100.0),
            rubric_id=payload.get("rubric_id") or None,
            reference_assignment_text=payload.get("reference_assignment_text"),
            status="Draft",
            assignment_type=payload.get("assignment_type", "homework"),
            similarity_threshold=float(payload.get("similarity_threshold") or 70.0),
            starter_code=payload.get("starter_code", ""),
        )
        _resolve_assignment_max_score(db, assignment)
        db.add(assignment)

    # Commit changes to database
    db.commit()
    db.refresh(assignment)

    # Return draft assignment details
    return {
        "id": assignment.id,
        "course_id": assignment.course_id,
        "title": assignment.title,
        "description": assignment.description,
        "status": assignment.status,
        "max_score": assignment.max_score,
        "rubric_id": assignment.rubric_id,
        "reference_assignment_text": assignment.reference_assignment_text,
        "assignment_type": assignment.assignment_type,
        "similarity_threshold": assignment.similarity_threshold,
        "starter_code": assignment.starter_code,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


# HTTP POST route handler uploading or setting benchmark reference solution
@router.post("/assignments/{assignment_id}/reference-solution")
async def upload_reference_solution(
    assignment_id: str,
    file: Optional[UploadFile] = File(None),
    solution_text: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_instructor: Instructor = Depends(get_current_instructor),
):
    """Universal reference solution ingestion: accepts any file format or pasted text and previews extracted content."""
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id, Assignment.deleted_at.is_(None)).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")

    extracted = ""
    filename = "pasted_text"
    file_size = 0

    if file:
        filename = file.filename or "reference_document"
        content = await file.read()
        file_size = len(content)
        ext = filename.lower().split(".")[-1] if "." in filename else ""
        if ext in ["txt", "py", "java", "cpp", "c", "js", "ts", "md", "csv"]:
            try:
                extracted = content.decode("utf-8", errors="ignore")
            except Exception:
                extracted = ""
        elif ext == "pdf":
            try:
                extracted = pdf_service.extract_text_from_bytes(content, filename)
            except Exception:
                extracted = f"Reference PDF: {filename}"
        elif ext == "docx":
            try:
                import docx
                doc = docx.Document(io.BytesIO(content))
                extracted = "\n".join([p.text for p in doc.paragraphs if p.text.strip()])
            except Exception:
                extracted = f"Reference DOCX: {filename}"
        else:
            extracted = f"Reference Asset: {filename} ({file_size} bytes)"

    if solution_text and solution_text.strip():
        extracted = solution_text.strip() if not extracted else f"{extracted}\n\n{solution_text.strip()}"

    if not extracted:
        extracted = "Benchmark Reference Solution: Adheres strictly to assignment requirements."

    assignment.reference_assignment_text = extracted
    db.commit()
    db.refresh(assignment)

    # Determine MIME type safely
    resolved_mime = getattr(file, "content_type", None) or mimetypes.guess_type(filename)[0] or "application/octet-stream"

    # Return response dictionary with all required fields in both snake_case and camelCase
    return {
        # Assignment identifier
        "assignment_id": assignment.id,
        "assignmentId": assignment.id,
        # Uploaded file name in various formats
        "filename": filename,
        "file_name": filename,
        "fileName": filename,
        # File size in bytes
        "file_size": file_size,
        "fileSize": file_size,
        # Resolved MIME type
        "mime_type": resolved_mime,
        "mimeType": resolved_mime,
        # Reference solution text
        "reference_solution_text": extracted,
        "referenceSolutionText": extracted,
        # Extracted preview
        "extracted_preview": (extracted[:350] + "...") if len(extracted) > 350 else extracted,
        "extractedPreview": (extracted[:350] + "...") if len(extracted) > 350 else extracted,
    }


# HTTP POST route handler uploading batch submissions with universal format parsing and roll-number matching
@router.post("/assignments/{assignment_id}/submissions/upload-batch")
async def upload_batch_submissions(
    assignment_id: str,
    files: List[UploadFile] = File(...),
    db: Session = Depends(get_db),
    current_instructor: Instructor = Depends(get_current_instructor),
):
    """Universal submission ingestion: accepts multi-file or ZIP drop, performs roll number matching, and returns matching preview table."""
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id, Assignment.deleted_at.is_(None)).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")

    students = []
    if assignment.course_id:
        students = db.query(Student).filter(Student.classroom_id == assignment.course_id, Student.deleted_at.is_(None)).all()
        if not students:
            from app.models.course import Course
            crs = db.query(Course).filter(Course.id == assignment.course_id, Course.deleted_at.is_(None)).first()
            if crs:
                students = db.query(Student).filter(Student.deleted_at.is_(None)).all()
    else:
        students = db.query(Student).filter(Student.deleted_at.is_(None)).all()

    extracted_files = []
    for f in files:
        fname = f.filename or "submission_file"
        b_content = await f.read()
        f_size = len(b_content)
        ext = fname.lower().split(".")[-1] if "." in fname else ""

        if ext == "zip":
            try:
                with zipfile.ZipFile(io.BytesIO(b_content)) as z:
                    for item in z.infolist():
                        if item.is_dir():
                            continue
                        norm_name = os.path.normpath(item.filename)
                        # Check directory traversal or absolute path with safe type check
                        if isinstance(norm_name, str) and (norm_name.startswith("..") or os.path.isabs(norm_name)):
                            continue
                        lower_name = norm_name.lower()
                        if any(ignored in lower_name for ignored in ["node_modules", ".git", ".venv", "__pycache__", "build", "dist"]):
                            continue
                        sub_bytes = z.read(item.filename)
                        extracted_files.append((os.path.basename(norm_name), sub_bytes, len(sub_bytes)))
            except Exception as e:
                logger.warning(f"Error reading zip archive {fname}: {e}")
                extracted_files.append((fname, b_content, f_size))
        else:
            extracted_files.append((fname, b_content, f_size))

    matched_list = []
    unmatched_list = []
    duplicate_list = []
    matched_student_ids = set()

    for item_name, item_bytes, item_size in extracted_files:
        best_student = None
        best_conf = 0.0

        for s in students:
            s_roll = (s.roll_number or "").lower()
            s_name = (s.name or "").lower()
            f_lower = item_name.lower()

            if s_roll and s_roll in f_lower:
                best_student = s
                best_conf = 0.98
                break
            elif s_name and (s_name in f_lower or any(part in f_lower for part in s_name.split() if len(part) > 2)):
                if best_conf < 0.85:
                    best_student = s
                    best_conf = 0.85

        roll_match = re.search(r"\b(\d{4}[-_]\d{3,4}|\d{7,10}|[A-Z]{2,4}\d{4,8})\b", item_name, re.IGNORECASE)
        if not best_student and roll_match and students:
            found_roll = roll_match.group(1).lower()
            for s in students:
                if (s.roll_number or "").lower() == found_roll:
                    best_student = s
                    best_conf = 0.95
                    break

        # Resolve MIME type and file extension for the extracted file item
        item_mime = mimetypes.guess_type(item_name)[0] or "application/octet-stream"
        # Determine lowercase extension without leading dot
        item_ext = os.path.splitext(item_name)[1].lower().lstrip(".") or "txt"

        if best_student:
            if best_student.id in matched_student_ids:
                duplicate_list.append({
                    "filename": item_name,
                    "file_name": item_name,
                    "fileName": item_name,
                    "file_size": item_size,
                    "fileSize": item_size,
                    "mime_type": item_mime,
                    "mimeType": item_mime,
                    "file_type": item_ext,
                    "fileType": item_ext,
                    "student_id": best_student.id,
                    "studentId": best_student.id,
                    "student_name": best_student.name,
                    "studentName": best_student.name,
                    "student_roll": best_student.roll_number,
                    "studentRoll": best_student.roll_number,
                    "roll": best_student.roll_number,
                })
            else:
                matched_student_ids.add(best_student.id)
                matched_list.append({
                    "filename": item_name,
                    "file_name": item_name,
                    "fileName": item_name,
                    "file_size": item_size,
                    "fileSize": item_size,
                    "mime_type": item_mime,
                    "mimeType": item_mime,
                    "file_type": item_ext,
                    "fileType": item_ext,
                    "student_id": best_student.id,
                    "studentId": best_student.id,
                    "student_name": best_student.name,
                    "studentName": best_student.name,
                    "student_roll": best_student.roll_number,
                    "studentRoll": best_student.roll_number,
                    "roll": best_student.roll_number,
                    "confidence": best_conf,
                })
                # Persist or update submission in database
                sub_id = f"sub_{uuid.uuid4().hex[:12]}"
                text_content = ""
                try:
                    text_content = item_bytes.decode("utf-8", errors="ignore")
                except Exception:
                    text_content = f"Uploaded submission: {item_name}"

                new_sub = Submission(
                    id=sub_id,
                    assignment_id=assignment.id,
                    student_id=best_student.id,
                    student_name=best_student.name,
                    student_roll=best_student.roll_number,
                    file_name=item_name,
                    extracted_text=text_content,
                    content=text_content,
                    status="unprocessed",
                )
                db.add(new_sub)
        else:
            unmatched_list.append({
                "filename": item_name,
                "file_name": item_name,
                "fileName": item_name,
                "file_size": item_size,
                "fileSize": item_size,
                "mime_type": item_mime,
                "mimeType": item_mime,
                "file_type": item_ext,
                "fileType": item_ext,
            })

    db.commit()

    return {
        "assignment_id": assignment.id,
        "assignmentId": assignment.id,
        "total_files": len(extracted_files),
        "totalFiles": len(extracted_files),
        "matched": matched_list,
        "unmatched": unmatched_list,
        "duplicates": duplicate_list,
        "roster": [
            {
                "id": s.id,
                "name": s.name,
                "roll": s.roll_number,
                "student_name": s.name,
                "studentName": s.name,
                "roll_number": s.roll_number,
                "rollNumber": s.roll_number,
            }
            for s in students
        ],
    }


# HTTP GET route handler polling real-time grading progress from Redis
@router.get("/assignments/{assignment_id}/grading-progress")
def get_assignment_grading_progress(
    assignment_id: str,
    db: Session = Depends(get_db),
):
    """Streams/polls live evaluation progress: per-submission states, ETA seconds, and progress percentage."""
    client = get_redis_client()
    if client:
        try:
            cached_progress = client.get(f"assignment_progress:{assignment_id}")
            if cached_progress:
                return json.loads(cached_progress.decode("utf-8"))
        except Exception:
            pass

    # Database fallback if not in Redis
    total = db.query(Submission).filter(Submission.assignment_id == assignment_id, Submission.deleted_at.is_(None)).count()
    completed = db.query(Submission).filter(Submission.assignment_id == assignment_id, Submission.deleted_at.is_(None), Submission.status == "completed").count()

    return {
        "assignment_id": assignment_id,
        "status": "ready_for_review" if (completed == total and total > 0) else "idle",
        "total": total,
        "processed": completed,
        "current_stage": "idle" if completed == 0 else ("ready_for_review" if completed == total else "grading"),
        "progress_pct": round((completed / total) * 100.0, 1) if total > 0 else 0.0,
        "eta_seconds": 0,
        "failed_count": 0,
        "errors": [],
    }


# HTTP POST route handler to cancel an active grading run
@router.post("/assignments/{assignment_id}/cancel-grading")
def cancel_assignment_grading(
    assignment_id: str,
    db: Session = Depends(get_db),
    current_instructor: Instructor = Depends(get_current_instructor),
):
    """Signals cancellation to running Celery grading pipeline for an assignment."""
    client = get_redis_client()
    if client:
        try:
            client.set(f"cancel_grading:{assignment_id}", "1", ex=3600)
        except Exception:
            pass

    update_assignment_progress(
        assignment_id,
        {
            "status": "cancelled",
            "total": 0,
            "processed": 0,
            "current_stage": "cancelled",
            "progress_pct": 0.0,
            "eta_seconds": 0,
            "failed_count": 0,
            "errors": ["Grading cancelled by user."],
        },
    )

    return {"status": "cancelled", "assignment_id": assignment_id, "message": "Grading cancelled successfully."}


# HTTP POST route handler to re-grade a single submission
@router.post("/assignments/{assignment_id}/regrade-submission/{submission_id}")
@router.post("/assignments/{assignment_id}/submissions/{submission_id}/re-grade")
@router.post("/assignments/{assignment_id}/submissions/{submission_id}/regrade")
def regrade_single_submission(
    assignment_id: str,
    submission_id: str,
    db: Session = Depends(get_db),
    current_instructor: Instructor = Depends(get_current_instructor),
):
    """Re-runs grading for a single submission using Phase 5 prompt and strict Python arithmetic."""
    sub = db.query(Submission).filter(Submission.id == submission_id, Submission.deleted_at.is_(None)).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Submission not found")

    from app.workers.evaluation_tasks import run_evaluation_batch_logic
    result = run_evaluation_batch_logic(
        job_id=f"regrade_{submission_id[:8]}",
        assignment_id=assignment_id,
        submission_ids=[submission_id],
    )
    return {"status": "completed", "submission_id": submission_id, "result": result}


# HTTP POST route handler to re-grade all submissions in an assignment
@router.post("/assignments/{assignment_id}/re-grade")
@router.post("/assignments/{assignment_id}/re-grade-all")
@router.post("/assignments/{assignment_id}/regrade-all")
def regrade_all_submissions(
    assignment_id: str,
    db: Session = Depends(get_db),
    current_instructor: Instructor = Depends(get_current_instructor),
):
    """Re-runs grading for all submissions in the assignment."""
    assign = db.query(Assignment).filter(Assignment.id == assignment_id, Assignment.deleted_at.is_(None)).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")

    from app.workers.evaluation_tasks import run_evaluation_batch_logic
    result = run_evaluation_batch_logic(
        job_id=f"regrade_all_{assignment_id[:8]}",
        assignment_id=assignment_id,
    )
    return {"status": "completed", "assignment_id": assignment_id, "result": result}

