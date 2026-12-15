"""Regression tests for database pipeline cleanup, soft-delete filtering, and rubric total marks."""

from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.core.security import create_access_token, ferpa_cipher
from app.main import app
from app.models.assignment import Assignment
from app.models.batch_job import BatchJob
from app.models.course import Course
from app.models.draft_grade import DraftGrade
from app.models.instructor import Instructor
from app.models.rubric import Rubric
from app.models.submission import Submission
from app.services.gemini_service import gemini_service
from app.workers.evaluation_tasks import run_evaluation_batch_logic


def _auth_headers(db) -> dict:
    """Create or reuse a test instructor and return Authorization headers."""
    inst_id = "inst_pipeline_test"
    instructor = db.query(Instructor).filter(Instructor.id == inst_id).first()
    if not instructor:
        instructor = Instructor(
            id=inst_id,
            email="pipeline_test@verism.ai",
            name="Pipeline Test Instructor",
            hashed_password="hashed_dummy_password",
        )
        db.add(instructor)
        db.commit()
    token = create_access_token(inst_id)
    return {"Authorization": f"Bearer {token}"}


def test_soft_deleted_assignment_stays_hidden_across_listings_and_detail():
    """Verify soft-deleted assignments do not reappear in list/course/detail endpoints."""
    client = TestClient(app)
    db = SessionLocal()
    headers = _auth_headers(db)

    course_id = "c_softdel_pipe"
    assign_id = "a_softdel_pipe"
    course = Course(
        id=course_id,
        name="Pipeline Cleanup Course",
        code="PLC-101",
        section="A",
        instructor_id="inst_pipeline_test",
    )
    assign = Assignment(
        id=assign_id,
        course_id=course_id,
        title="Assignment To Delete",
        description="Should stay hidden after DELETE",
        max_score=40.0,
    )
    try:
        db.query(Assignment).filter(Assignment.id == assign_id).delete()
        db.query(Course).filter(Course.id == course_id).delete()
        db.commit()

        db.add(course)
        db.flush()
        db.add(assign)
        db.commit()
    finally:
        db.close()

    del_res = client.delete(f"/api/v1/assignments/{assign_id}", headers=headers)
    assert del_res.status_code == 200, del_res.text

    list_res = client.get("/api/v1/assignments", headers=headers)
    assert list_res.status_code == 200
    assert all(a["id"] != assign_id for a in list_res.json())

    course_assigns_res = client.get(f"/api/v1/courses/{course_id}/assignments", headers=headers)
    assert course_assigns_res.status_code == 200
    assert all(a["id"] != assign_id for a in course_assigns_res.json())

    detail_res = client.get(f"/api/v1/assignments/{assign_id}", headers=headers)
    assert detail_res.status_code == 404

    trash_res = client.get("/api/v1/trash", headers=headers)
    assert trash_res.status_code == 200
    assert any(it["id"] == assign_id for it in trash_res.json()["items"])

    # Clean up test records permanently
    client.delete(f"/api/v1/trash/permanent/Assignment/{assign_id}", headers=headers)
    client.delete(f"/api/v1/trash/permanent/Course/{course_id}", headers=headers)


def test_rubric_calculates_assignment_total_marks_without_100_fallback():
    """Verify total_max_score and assignment max_score derive from rubric criteria sum."""
    client = TestClient(app)
    db = SessionLocal()
    headers = _auth_headers(db)

    course_id = "c_rubric_marks"
    course = Course(
        id=course_id,
        name="Rubric Marks Course",
        code="RMC-202",
        section="A",
        instructor_id="inst_pipeline_test",
    )
    try:
        db.query(Assignment).filter(Assignment.course_id == course_id).delete()
        db.query(Rubric).filter(Rubric.course_id == course_id).delete()
        db.query(Course).filter(Course.id == course_id).delete()
        db.commit()

        db.add(course)
        db.commit()
    finally:
        db.close()

    rubric_res = client.post(
        "/api/v1/rubrics",
        headers=headers,
        json={
            "name": "35 Marks Rubric",
            "course_id": course_id,
            "criteria": [
                {"name": "Correctness", "description": "Logic", "max_points": 15.0, "weight": 15.0},
                {"name": "Complexity", "description": "Big-O", "max_points": 20.0, "weight": 20.0},
            ],
        },
    )
    assert rubric_res.status_code == 200, rubric_res.text
    rub_data = rubric_res.json()
    assert rub_data["total_max_score"] == 35.0
    assert rub_data["total_marks"] == 35.0

    assign_res = client.post(
        "/api/v1/assignments",
        headers=headers,
        json={
            "course_id": course_id,
            "title": "Dynamic Max Score Assignment",
            "description": "Tests rubric sum propagation",
            "rubric_id": rub_data["id"],
        },
    )
    assert assign_res.status_code == 200, assign_res.text
    assign_data = assign_res.json()
    assert assign_data["max_score"] == 35.0

    # Clean up test records
    db = SessionLocal()
    try:
        db.query(Assignment).filter(Assignment.id == assign_data["id"]).delete()
        db.query(Rubric).filter(Rubric.id == rub_data["id"]).delete()
        db.query(Course).filter(Course.id == course_id).delete()
        db.commit()
    finally:
        db.close()


def test_gemini_criterion_scaling_uses_rubric_points_and_weights():
    """Verify Phase 5 criterion scoring respects direct rubric marks and normalized weights."""
    fake_payload = {
        "readable": True,
        "prompt_injection_detected": False,
        "overall_feedback": "Solid work.",
        "criteria": [
            {
                "criterion_id": "c1",
                "tier_id": "c1_t1",
                "confidence": 0.95,
                "justification": "Full marks",
                "evidence": ["def solve(): return 1"],
            },
            {
                "criterion_id": "c2",
                "tier_id": "c2_t2",
                "confidence": 0.90,
                "justification": "Half marks",
                "evidence": ["O(n^2)"],
            },
        ],
    }
    direct_rubric = [
        {
            "id": "c1",
            "name": "Correctness",
            "max_points": 15.0,
            "weight": 15.0,
            "levels": [
                {"id": "c1_t1", "level_name": "Exemplary", "points": 15.0},
                {"id": "c1_t2", "level_name": "Partial", "points": 7.5},
            ],
        },
        {
            "id": "c2",
            "name": "Efficiency",
            "max_points": 20.0,
            "weight": 20.0,
            "levels": [
                {"id": "c2_t1", "level_name": "Exemplary", "points": 20.0},
                {"id": "c2_t2", "level_name": "Partial", "points": 10.0},
            ],
        },
    ]

    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(text=json.dumps(fake_payload))
        )
    )
    with patch.object(gemini_service, "client", fake_client):
        res = gemini_service.evaluate_with_phase5_prompt(
            submission_text="def solve():\n    return 1\n" * 4,
            rubric_criteria=direct_rubric,
            reference_solution="def solve(): return 1",
            max_score=35.0,
        )

    assert res["max_score"] == 35.0
    assert res["score"] == 25.0
    assert [c["max"] for c in res["criteria_evaluations"]] == [15.0, 20.0]
    assert [c["score"] for c in res["criteria_evaluations"]] == [15.0, 10.0]


def test_evaluation_worker_persists_draft_grade_native_datetimes_and_rubric_max():
    """Verify worker writes DraftGrade with native datetimes, rubric max_score, and no .db files."""
    db = SessionLocal()
    _auth_headers(db)

    course_id = "c_worker_pipe"
    rubric_id = "r_worker_pipe"
    assign_id = "a_worker_pipe"
    sub_id = "sub_worker_pipe"
    course = Course(
        id=course_id,
        name="Worker Pipeline Course",
        code="WPC-303",
        section="A",
        instructor_id="inst_pipeline_test",
    )
    rubric = Rubric(
        id=rubric_id,
        course_id=course_id,
        name="35 Mark Worker Rubric",
        total_max_score=35.0,
    )
    from app.models.rubric import RubricCriterion

    crit1 = RubricCriterion(
        id="rc_worker_1",
        rubric_id=rubric_id,
        name="Correctness",
        description="Logic correctness",
        weight=15.0,
        max_points=15.0,
        levels=[
            {"id": "rc_worker_1_t1", "level_name": "Exemplary", "points": 15.0},
            {"id": "rc_worker_1_t2", "level_name": "Developing", "points": 7.5},
        ],
    )
    crit2 = RubricCriterion(
        id="rc_worker_2",
        rubric_id=rubric_id,
        name="Modularity",
        description="Code modularity",
        weight=20.0,
        max_points=20.0,
        levels=[
            {"id": "rc_worker_2_t1", "level_name": "Exemplary", "points": 20.0},
            {"id": "rc_worker_2_t2", "level_name": "Developing", "points": 10.0},
        ],
    )
    assign = Assignment(
        id=assign_id,
        course_id=course_id,
        rubric_id=rubric_id,
        title="Worker Rubric Test Assignment",
        description="Implement clean Python function",
        max_score=35.0,
        reference_assignment_text="def add(a, b): return a + b",
    )
    sub = Submission(
        id=sub_id,
        assignment_id=assign_id,
        student_name_encrypted=ferpa_cipher.encrypt("Alice Test"),
        student_roll_encrypted=ferpa_cipher.encrypt("CS-101"),
        file_name="alice_solution.py",
        file_path="memory://alice_solution.py",
        file_type="py",
        extracted_text="def add(a, b):\n    # returns the exact integer sum of inputs a and b\n    return a + b\n",
        content="def add(a, b):\n    # returns the exact integer sum of inputs a and b\n    return a + b\n",
        status="queued",
    )

    try:
        db.query(DraftGrade).filter(DraftGrade.submission_id == sub_id).delete()
        db.query(Submission).filter(Submission.id == sub_id).delete()
        db.query(Assignment).filter(Assignment.id == assign_id).delete()
        db.query(RubricCriterion).filter(RubricCriterion.rubric_id == rubric_id).delete()
        db.query(Rubric).filter(Rubric.id == rubric_id).delete()
        db.query(Course).filter(Course.id == course_id).delete()
        db.commit()

        db.add(course)
        db.add(rubric)
        db.flush()
        db.add(crit1)
        db.add(crit2)
        db.add(assign)
        db.flush()
        db.add(sub)
        db.commit()
    finally:
        db.close()

    mocked_eval = {
        "success": True,
        "score": 25.0,
        "max_score": 35.0,
        "overall_feedback": "Good modular function.",
        "requires_manual_review": False,
        "routing_reasons": [],
        "criteria_evaluations": [
            {
                "criterion_id": "rc_worker_1",
                "criterion_name": "Correctness",
                "tier_id": "rc_worker_1_t1",
                "tier_name": "Exemplary",
                "tier_points": 15.0,
                "max": 15.0,
                "score": 15.0,
                "justification": "Matches spec.",
                "evidence": ["return a + b"],
                "confidence": 0.96,
            },
            {
                "criterion_id": "rc_worker_2",
                "criterion_name": "Modularity",
                "tier_id": "rc_worker_2_t2",
                "tier_name": "Developing",
                "tier_points": 10.0,
                "max": 20.0,
                "score": 10.0,
                "justification": "Single helper only.",
                "evidence": ["def add(a, b):"],
                "confidence": 0.88,
            },
        ],
    }

    with (
        patch.object(gemini_service, "evaluate_with_phase5_prompt", return_value=mocked_eval),
        patch("app.workers.evaluation_tasks.vector_service.ensure_collection", return_value=None),
    ):
        result = run_evaluation_batch_logic(
            job_id="job_worker_pipe",
            assignment_id=assign_id,
            submission_ids=[sub_id],
            rubric_id=rubric_id,
        )

    assert result["status"] == "SUCCESS"
    assert result["processed"] == 1

    db = SessionLocal()
    try:
        draft = db.query(DraftGrade).filter(DraftGrade.submission_id == sub_id).first()
        assert draft is not None
        assert draft.max_score == 35.0
        assert draft.suggested_score == 25.0
        assert draft.total_score == 25.0
        assert isinstance(draft.created_at, datetime)
        assert isinstance(draft.updated_at, datetime)
    finally:
        db.query(DraftGrade).filter(DraftGrade.submission_id == sub_id).delete()
        db.query(BatchJob).filter(BatchJob.id == "job_worker_pipe").delete()
        db.query(Submission).filter(Submission.id == sub_id).delete()
        db.query(Assignment).filter(Assignment.id == assign_id).delete()
        db.query(RubricCriterion).filter(RubricCriterion.rubric_id == rubric_id).delete()
        db.query(Rubric).filter(Rubric.id == rubric_id).delete()
        db.query(Course).filter(Course.id == course_id).delete()
        db.commit()
        db.close()

    repo_root = Path(__file__).resolve().parents[2]
    assert list(repo_root.rglob("*.db")) == []


def test_gemini_interactions_api_with_search_and_plagiarism_words():
    """Verify Gemini Interactions API path parses fenced JSON, search steps, and peer/AI plagiarised words."""
    interaction_json = {
        "readable": True,
        "prompt_injection_detected": False,
        "criteria": [
            {
                "criterion_id": "c1",
                "tier_id": "c1_t1",
                "confidence": 0.92,
                "justification": "Correct recursive base case.",
                "evidence": ["if n <= 1: return n"],
            }
        ],
        "overall_feedback": "Clear recursive structure.",
        "strengths": ["Clean recursion"],
        "improvements": ["Add memoization"],
        "flags": [],
        "ai_plagiarism_percentage": 42.5,
        "ai_likelihood_rating": "Medium",
        "ai_plagiarised_words": ["Furthermore, it is crucial to consider"],
        "peer_plagiarism_percentage": 18.0,
        "peer_plagiarised_words": ["def fib_dp_helper(n):"],
        "web_plagiarism_percentage": 12.0,
        "web_sources": [],
    }

    calls = []

    class FakeInteractions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                output_text=f"```json\n{json.dumps(interaction_json)}\n```",
                steps=[
                    SimpleNamespace(
                        type="google_search_result",
                        result=[
                            SimpleNamespace(
                                url="https://example.com/fib",
                                title="Fibonacci Reference",
                                snippet="if n <= 1: return n",
                            )
                        ],
                    ),
                    SimpleNamespace(
                        type="model_output",
                        content=[SimpleNamespace(type="text", text=json.dumps(interaction_json))],
                    ),
                ],
            )

    fake_client = SimpleNamespace(interactions=FakeInteractions())
    rubric = [
        {
            "id": "c1",
            "name": "Correctness",
            "max_points": 20.0,
            "weight": 20.0,
            "levels": [{"id": "c1_t1", "level_name": "Exemplary", "points": 20.0}],
        }
    ]

    with patch.object(gemini_service, "client", fake_client):
        res = gemini_service.evaluate_with_phase5_prompt(
            submission_text="def fib_dp_helper(n):\n    if n <= 1: return n\n" * 3,
            rubric_criteria=rubric,
            reference_solution="def fib(n): return n if n <= 1 else fib(n-1)+fib(n-2)",
            max_score=20.0,
            peer_submissions_context="Peer 1: def fib_dp_helper(n): pass",
        )

    assert len(calls) == 1
    assert calls[0]["model"].startswith("models/")
    assert calls[0]["tools"] == [{"type": "google_search"}]
    assert calls[0]["generation_config"] == {"max_output_tokens": 65536, "thinking_level": "high"}
    assert res["score"] == 20.0
    assert res["max_score"] == 20.0
    assert res["ai_plagiarism_percentage"] == 42.5
    assert res["peer_plagiarism_percentage"] == 18.0
    assert res["web_plagiarism_percentage"] == 12.0
    assert res["ai_plagiarised_words"] == ["Furthermore, it is crucial to consider"]
    assert res["peer_plagiarised_words"] == ["def fib_dp_helper(n):"]
    assert res["web_sources"] == [
        {"url": "https://example.com/fib", "title": "Fibonacci Reference", "snippet": "if n <= 1: return n", "match_pct": None}
    ]

