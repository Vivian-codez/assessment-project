# Module docstring explaining course management API endpoints
"""Course Management API endpoints."""

# Import uuid module to generate unique identifiers for new courses
import uuid
# Import List generic type annotation from typing module for response serialization
from typing import List
# Import FastAPI components for routing, dependencies, HTTP error responses, and query parameters
from fastapi import APIRouter, Depends, HTTPException, Query
# Import Session from SQLAlchemy ORM for database transaction management
from sqlalchemy.orm import Session

# Import application settings singleton containing configuration constants
from app.core.config import settings
# Import database session generator dependency
from app.core.database import get_db
# Import Course database model
from app.models.course import Course
# Import Classroom database model
from app.models.classroom import Classroom
# Import Student database model
from app.models.student import Student
# Import Assignment database model
from app.models.assignment import Assignment
# Import Submission database model
from app.models.submission import Submission
# Import DraftGrade database model
from app.models.draft_grade import DraftGrade
# Import SimilarityMatch database model
from app.models.similarity_match import SimilarityMatch
# Import Pydantic schemas for course creation, summary response, and detailed response
from app.schemas.course import CourseCreate, CourseResponse, CourseDetailResponse
# Import authentication dependency resolving the current instructor
from app.api.v1.auth import get_current_instructor
# Import Instructor database model
from app.models.instructor import Instructor
# Import application logger for debugging and operational notices
from app.core.logging import logger

# Initialize FastAPI router instance with /courses prefix and Courses tag
router = APIRouter(prefix="/courses", tags=["Courses"])


# HTTP GET route handler returning list of courses with calculated metrics
@router.get("", response_model=List[CourseResponse])
def get_courses(
    # Search query parameter filtering by course name, code, or section
    search: str = Query("", description="Search by name, code, or section"),
    # Inject active SQLAlchemy database session dependency
    db: Session = Depends(get_db),
    # Require authenticated instructor dependency
    instructor: Instructor = Depends(get_current_instructor),
):
    # Route docstring describing course list retrieval
    """Retrieve all courses for the instructor dashboard."""
    # Query courses from PostgreSQL strictly scoped to current authenticated instructor
    query = db.query(Course)
    if instructor and instructor.id:
        courses = query.filter(
            Course.instructor_id == instructor.id,
            Course.deleted_at.is_(None),
        ).order_by(Course.created_at.desc()).all()
    else:
        courses = []

    # Check if a non-empty search query string was provided
    if search:
        # Convert search query to lowercase for case-insensitive matching
        search_lower = search.lower()
        # Filter courses whose name, code, or section contain search query
        courses = [
            # Retain matching course
            c for c in courses
            # Match search against lowercase name
            if search_lower in (c.name or "").lower()
            # Match search against lowercase code
            or search_lower in (c.code or "").lower()
            # Match search against lowercase section
            or search_lower in (c.section or "").lower()
        ]

    # Initialize list to hold serialized course response models
    results = []
    # Iterate over each resolved course entity
    for c in courses:
        # Calculate real-time counts excluding soft-deleted assignments and submissions
        assignment_ids = [a.id for a in c.assignments if a.deleted_at is None]
        assign_count = len(assignment_ids)

        pending_reviews = 0
        similarity_flags = 0

        if assignment_ids:
            pending_reviews = (
                db.query(DraftGrade)
                .join(Submission, DraftGrade.submission_id == Submission.id)
                .filter(Submission.assignment_id.in_(assignment_ids), Submission.deleted_at.is_(None))
                .filter(DraftGrade.status != "approved")
                .count()
            )
            similarity_flags = (
                db.query(SimilarityMatch)
                .filter(SimilarityMatch.assignment_id.in_(assignment_ids))
                .filter(SimilarityMatch.status == "High similarity")
                .count()
            )

        # Get live student count from Student table if enrolled
        # Count enrolled student records matching course ID as classroom ID
        live_students = db.query(Student).filter(Student.classroom_id == c.id, Student.deleted_at.is_(None)).count()
        # Strictly use relational database count as single source of truth without legacy mock fallbacks
        student_count = live_students

        # Append formatted CourseResponse model to results list
        results.append(
            # Instantiate CourseResponse schema
            CourseResponse(
                # Set course ID
                id=c.id,
                # Set course name
                name=c.name,
                # Set course catalog code
                code=c.code,
                # Set section identifier
                section=c.section,
                # Set UI color theme tone
                tone=c.tone,
                # Set legacy students count attribute
                students=student_count,
                # Set modern students count attribute
                students_count=student_count,
                # Set legacy assignments count attribute
                assignments=assign_count,
                # Set modern assignments count attribute
                assignments_count=assign_count,
                # Set legacy reviews count attribute
                reviews=pending_reviews,
                # Set modern reviews count attribute
                reviews_count=pending_reviews,
                # Set legacy flags count attribute
                flags=similarity_flags,
                # Set modern flags count attribute
                flags_count=similarity_flags,
            )
        )
    # Return complete list of serialized course responses
    return results


# HTTP GET route handler returning detailed metrics for a specific course
@router.get("/{course_id}", response_model=CourseDetailResponse)
def get_course_detail(
    # Course ID string extracted from path parameter
    course_id: str,
    # Inject active SQLAlchemy database session dependency
    db: Session = Depends(get_db),
    # Require authenticated instructor dependency
    instructor: Instructor = Depends(get_current_instructor),
):
    # Route docstring describing course detail retrieval
    """Retrieve detailed metadata and health metrics for a course."""
    # Query database for active course matching course_id
    course = db.query(Course).filter(Course.id == course_id, Course.deleted_at.is_(None)).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    assignment_ids = [a.id for a in course.assignments if a.deleted_at is None]
    pending_reviews = (
        db.query(DraftGrade)
        .join(Submission, DraftGrade.submission_id == Submission.id)
        .filter(Submission.assignment_id.in_(assignment_ids), Submission.deleted_at.is_(None))
        .filter(DraftGrade.status != "approved")
        .count()
    ) if assignment_ids else 0

    live_students = db.query(Student).filter(Student.classroom_id == course.id, Student.deleted_at.is_(None)).count()
    student_count = live_students

    return CourseDetailResponse(
        id=course.id,
        name=course.name,
        code=course.code,
        section=course.section,
        tone=course.tone,
        students=student_count,
        assignments=len(assignment_ids),
        reviews=pending_reviews,
        flags=0,
        health="On track",
        next_deadline="—",
        average_score=0.0,
    )


# HTTP POST route handler creating a new course entity
@router.post("", response_model=CourseResponse)
def create_course(
    # Validate incoming JSON creation payload using CourseCreate schema
    payload: CourseCreate,
    # Inject active SQLAlchemy database session dependency
    db: Session = Depends(get_db),
    # Require authenticated instructor dependency
    instructor: Instructor = Depends(get_current_instructor),
):
    # Route docstring describing course creation
    """Add a new course with duplicate code validation."""
    # Extract instructor ID if instructor is present
    inst_id = instructor.id if instructor else None
    # Validate that instructor identity exists
    if not inst_id:
        # Raise unauthorized exception
        raise HTTPException(status_code=401, detail="Authentication required to create a course.")

    # Clean and strip whitespace from course name and code
    clean_name = payload.name.strip()
    clean_code = payload.code.strip()
    # Check that required fields are non-empty
    if not clean_name or not clean_code:
        # Raise bad request exception
        raise HTTPException(status_code=400, detail="Course name and course catalog code are required.")

    # Check for duplicate course code within instructor workspace
    existing_duplicate = db.query(Course).filter(
        Course.instructor_id == inst_id,
        Course.code == clean_code,
        Course.deleted_at.is_(None),
    ).first()
    # If duplicate course found, abort with clear diagnostic message
    if existing_duplicate:
        # Raise 400 Bad Request exception
        raise HTTPException(
            status_code=400,
            detail=f"A course with code '{clean_code}' already exists in your workspace.",
        )

    # Generate unique UUID string for new course
    course_id = str(uuid.uuid4())
    # Instantiate new Course database model
    new_course = Course(
        # Set course ID
        id=course_id,
        # Set course name from payload
        name=clean_name,
        # Set course code from payload
        code=clean_code,
        # Set section from payload
        section=payload.section,
        # Set UI color tone from payload
        tone=payload.tone,
        # Set student enrollment count from payload
        students_count=payload.students_count,
        # Set instructor foreign key
        instructor_id=inst_id,
    )
    # Stage new course entity in database session
    db.add(new_course)

    # Ensure matching Classroom row exists
    # Instantiate corresponding Classroom entity with identical ID
    new_classroom = Classroom(
        # Set classroom ID matching course ID
        id=course_id,
        # Set classroom name
        name=payload.name,
        # Set classroom code
        code=payload.code,
        # Set instructor foreign key
        instructor_id=inst_id,
    )
    # Stage new classroom entity in database session
    db.add(new_classroom)
    db.commit()
    db.refresh(new_course)

    return CourseResponse(
        # Set course ID
        id=new_course.id,
        # Set course name
        name=new_course.name,
        # Set course code
        code=new_course.code,
        # Set section
        section=new_course.section,
        # Set UI color tone
        tone=new_course.tone,
        # Set initial student count
        students=new_course.students_count,
        # Set initial assignment count to zero
        assignments=0,
        # Set initial reviews count to zero
        reviews=0,
        # Set initial flags count to zero
        flags=0,
    )


# HTTP DELETE route handler deleting a course and cascading children
@router.delete("/{course_id}", status_code=204)
def delete_course(
    # Course ID string extracted from URL path parameter
    course_id: str,
    # Inject active SQLAlchemy database session dependency
    db: Session = Depends(get_db),
    # Require authenticated instructor dependency
    instructor: Instructor = Depends(get_current_instructor),
):
    # Route docstring describing course deletion
    """Delete a course and all associated assignments and submissions."""
    # Query database for target course
    course = db.query(Course).filter(Course.id == course_id).first()
    # Check if target course does not exist
    if not course:
        # Raise HTTP 404 Not Found exception
        raise HTTPException(status_code=404, detail="Course not found")

    # Verify authorization: instructor must own the course
    if course.instructor_id and instructor and instructor.id and course.instructor_id != instructor.id:
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to delete this course.",
        )

    # Also delete corresponding classroom if exists
    # Query database for corresponding classroom
    cl = db.query(Classroom).filter(Classroom.id == course_id).first()
    # Check if corresponding classroom exists
    if cl:
        # Delete classroom entity from session
        db.delete(cl)

    # Delete course entity from session (cascades to assignments/submissions)
    db.delete(course)
    db.commit()

    # Return None for HTTP 204 No Content response
    return None


# HTTP GET route handler providing alias endpoint for course rubrics
@router.get("/{course_id}/rubrics")
def get_course_rubrics_alias(
    # Course ID string extracted from URL path parameter
    course_id: str,
    # Inject active SQLAlchemy database session dependency
    db: Session = Depends(get_db),
    # Require authenticated instructor dependency
    instructor: Instructor = Depends(get_current_instructor),
):
    # Route docstring describing rubric alias retrieval
    """Retrieve all rubrics for a given course (alias for /rubrics/courses/{course_id}/rubrics)."""
    # Lazy import list_rubrics handler from rubrics module
    from app.api.v1.rubrics import list_rubrics
    # Delegate to list_rubrics handler with course ID
    return list_rubrics(classroom_id=course_id, course_id=course_id, db=db, current_instructor=instructor)
