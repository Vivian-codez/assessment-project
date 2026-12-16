"""Regression tests for database pipeline cleanup, soft-delete filtering, and rubric total marks."""

from datetime import datetime
import json
import os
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
from app.models.rubric import Rubric, RubricCriterion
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
    assert "tools" not in calls[0]  # search=False by default unless ENABLE_WEB_SEARCH_GROUNDING=true
    assert calls[0]["generation_config"] == {"max_output_tokens": 65536, "thinking_level": "medium"}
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


def test_gemini_opt_in_search_fallback_and_429_503_exponential_backoff():
    """Verify opt-in search 429 falls back to search=False and transient 429/503 retries 3s, 6s, 12s, 24s."""
    from app.core.config import settings

    calls = []
    sleeps = []

    class FakeSearchAndRetryInteractions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if kwargs.get("tools"):
                raise RuntimeError("Error code: 429 - too_many_requests quota exceeded")
            if len(calls) == 2:
                raise RuntimeError("Error code: 503 - Service Unavailable")
            if len(calls) == 3:
                raise RuntimeError("Error code: 429 - RESOURCE_EXHAUSTED")
            return SimpleNamespace(
                output_text='{"readable": true, "prompt_injection_detected": false, "criteria": [{"criterion_id": "c1", "tier_id": "c1_t1", "justification": "ok", "evidence": ["x"], "confidence": 0.9}], "overall_feedback": "Good"}',
                steps=[],
            )

    fake_client = SimpleNamespace(interactions=FakeSearchAndRetryInteractions())
    rubric = [
        {
            "id": "c1",
            "name": "Correctness",
            "max_points": 10.0,
            "weight": 10.0,
            "levels": [{"id": "c1_t1", "level_name": "Exemplary", "points": 10.0}],
        }
    ]

    with (
        patch.object(settings, "ENABLE_WEB_SEARCH_GROUNDING", True),
        patch.object(gemini_service, "client", fake_client),
        patch("app.services.gemini_service.time.sleep", side_effect=lambda s: sleeps.append(s)),
    ):
        res = gemini_service.evaluate_with_phase5_prompt(
            submission_text="def ok():\n    return 42\n" * 4,
            rubric_criteria=rubric,
            max_score=10.0,
        )

    assert res["score"] == 10.0
    assert calls[0].get("tools") == [{"type": "google_search"}]
    assert all("tools" not in c for c in calls[1:])
    # Attempt 0 -> backoff ~3.x, Attempt 1 -> backoff ~6.x
    assert len(sleeps) == 2
    assert 3.0 <= sleeps[0] <= 4.0
    assert 6.0 <= sleeps[1] <= 7.0


def test_folder_batch_pacing_and_429_retry_persistence(tmp_path):
    """Verify folder batch worker enforces sequential Semaphore(1), delay, immediate commit, and 429 retry."""
    import asyncio
    from app.api.v1.folders import process_folder_evaluations
    from app.core.config import settings
    from app.models.assignment_folder import AssignmentFolder, FolderSubmission, EvaluationResult
    from app.models.user import User
    from app.services.tenant_gemini_service import tenant_gemini_evaluator

    db = SessionLocal()
    uid = "user_pace_test"
    fid = "folder_pace_test"
    s1_id = "fsub_pace_1"
    s2_id = "fsub_pace_2"

    try:
        db.query(EvaluationResult).filter(EvaluationResult.submission_id.in_([s1_id, s2_id])).delete()
        db.query(FolderSubmission).filter(FolderSubmission.id.in_([s1_id, s2_id])).delete()
        db.query(AssignmentFolder).filter(AssignmentFolder.id == fid).delete()
        db.query(User).filter(User.id == uid).delete()
        db.commit()

        db.add(User(id=uid, email="pace@verism.ai", name="Pace Teacher", hashed_password="x"))
        db.flush()
        db.add(AssignmentFolder(id=fid, user_id=uid, title="Pace Folder", rubric_text="Accuracy: 100%", status="processing"))
        db.flush()
        db.add(FolderSubmission(id=s1_id, folder_id=fid, student_identifier="S1", extracted_text="code one" * 10, evaluation_status="processing"))
        db.add(FolderSubmission(id=s2_id, folder_id=fid, student_identifier="S2", extracted_text="code two" * 10, evaluation_status="processing"))
        db.commit()
    finally:
        db.close()

    call_log = []
    sleep_log = []

    class FakeTenantInteractions:
        def create(self, **kwargs):
            call_log.append(kwargs)
            if len(call_log) == 1:
                raise RuntimeError("HTTP 429 rate limit")
            return SimpleNamespace(
                output_text='{"score": 88.0, "criteria_breakdown": {"Accuracy": {"score": 88.0}}, "feedback": "Well done.", "improvement_areas": []}',
                usage=SimpleNamespace(total_tokens=120),
            )

    fake_client = SimpleNamespace(interactions=FakeTenantInteractions())

    async def fake_sleep(secs):
        sleep_log.append(secs)

    with (
        patch.object(settings, "GEMINI_REQUEST_DELAY_SECONDS", 3.0),
        patch.object(tenant_gemini_evaluator, "client", fake_client),
        patch("app.api.v1.folders.asyncio.sleep", side_effect=fake_sleep),
        patch("app.services.tenant_gemini_service.asyncio.sleep", side_effect=fake_sleep),
    ):
        asyncio.run(process_folder_evaluations(fid, uid, "Accuracy: 100%", [s1_id, s2_id]))

    assert len(call_log) == 3  # S1 (429 retry + success) + S2 (success)
    assert all("tools" not in c for c in call_log)
    # Must contain 1 retry backoff (~3.x) and 1 inter-submission delay (3.0)
    assert any(s == 3.0 for s in sleep_log)
    assert any(3.0 <= s <= 4.0 for s in sleep_log)

    db = SessionLocal()
    try:
        sub1 = db.query(FolderSubmission).filter(FolderSubmission.id == s1_id).first()
        sub2 = db.query(FolderSubmission).filter(FolderSubmission.id == s2_id).first()
        assert sub1.evaluation_status == "completed"
        assert sub2.evaluation_status == "completed"
        assert db.query(EvaluationResult).filter(EvaluationResult.submission_id == s1_id).first().score == 88.0
        assert db.query(EvaluationResult).filter(EvaluationResult.submission_id == s2_id).first().score == 88.0
    finally:
        db.query(EvaluationResult).filter(EvaluationResult.submission_id.in_([s1_id, s2_id])).delete()
        db.query(FolderSubmission).filter(FolderSubmission.id.in_([s1_id, s2_id])).delete()
        db.query(AssignmentFolder).filter(AssignmentFolder.id == fid).delete()
        db.query(User).filter(User.id == uid).delete()
        db.commit()
        db.close()


def test_full_core_pipeline_store_evaluate_fetch_and_cascade_delete(tmp_path):
    """Verify full Store -> Evaluate & Plagiarism Check -> Fetch Table -> Cascade & Storage Delete."""
    client = TestClient(app)
    db = SessionLocal()
    headers = _auth_headers(db)

    course_id = "c_e2e_pipe"
    try:
        db.query(Course).filter(Course.id == course_id).delete()
        db.commit()
        db.add(
            Course(
                id=course_id,
                name="E2E Pipeline Course",
                code="E2E-404",
                section="A",
                instructor_id="inst_pipeline_test",
            )
        )
        db.commit()
    finally:
        db.close()

    # 1. Store Rubric + Assignment + Submissions (JSON + Multipart upload)
    rub_res = client.post(
        "/api/v1/rubrics",
        headers=headers,
        json={
            "name": "E2E 30pt Rubric",
            "course_id": course_id,
            "criteria": [
                {"name": "Correctness", "description": "Algorithm accuracy", "max_points": 20.0, "weight": 20.0},
                {"name": "Clarity", "description": "Code readability", "max_points": 10.0, "weight": 10.0},
            ],
        },
    )
    assert rub_res.status_code == 200, rub_res.text
    rubric_id = rub_res.json()["id"]

    assign_res = client.post(
        "/api/v1/assignments",
        headers=headers,
        json={
            "course_id": course_id,
            "title": "E2E Pipeline Assignment",
            "description": "Implement binary search",
            "rubric_id": rubric_id,
            "reference_assignment_text": "def bsearch(a, x): ...",
        },
    )
    assert assign_res.status_code == 200, assign_res.text
    assign_id = assign_res.json()["id"]
    assert assign_res.json()["max_score"] == 30.0

    # Store submission 1 (will succeed evaluation -> graded)
    sub1_res = client.post(
        f"/api/v1/assignments/{assign_id}/submissions",
        headers=headers,
        json={
            "student_name": "Alice E2E",
            "student_roll": "ROLL-01",
            "extracted_text": "def bsearch(arr, target):\n    lo, hi = 0, len(arr) - 1\n    while lo <= hi:\n        mid = (lo + hi) // 2\n        if arr[mid] == target: return mid\n        elif arr[mid] < target: lo = mid + 1\n        else: hi = mid - 1\n    return -1\n",
        },
    )
    assert sub1_res.status_code == 200, sub1_res.text
    sub1_id = sub1_res.json()["id"]
    assert sub1_res.json()["similarity"] is None
    assert sub1_res.json()["ai_content"] is None
    assert sub1_res.json()["web_plagiarism"] is None

    # Store submission 2 (will simulate Gemini failure -> grading_failed, without crashing batch)
    sub2_res = client.post(
        f"/api/v1/assignments/{assign_id}/submissions",
        headers=headers,
        json={
            "student_name": "Bob E2E",
            "student_roll": "ROLL-02",
            "extracted_text": "def linear_search(arr, target):\n    for idx, val in enumerate(arr):\n        if val == target:\n            return idx\n    return -1\n",
        },
    )
    assert sub2_res.status_code == 200, sub2_res.text
    sub2_id = sub2_res.json()["id"]

    # Attach a real temporary file path to sub1 to verify physical/storage deletion cascade
    dummy_file = tmp_path / "alice_e2e.txt"
    dummy_file.write_text("temp upload artifact")
    db = SessionLocal()
    try:
        s1_obj = db.query(Submission).filter(Submission.id == sub1_id).first()
        s1_obj.file_path = str(dummy_file)
        db.commit()
    finally:
        db.close()

    # 2. Evaluate & Plagiarism Check (1 succeeds -> graded, 1 fails -> grading_failed cleanly)
    def fake_phase5(**kwargs):
        if "bsearch" in kwargs.get("submission_text", ""):
            return {
                "success": True,
                "score": 28.0,
                "max_score": 30.0,
                "overall_feedback": "Clean O(log n) binary search.",
                "requires_manual_review": False,
                "routing_reasons": [],
                "ai_plagiarism_percentage": 12.5,
                "ai_likelihood_rating": "Low",
                "ai_plagiarised_words": [],
                "peer_plagiarism_percentage": 4.0,
                "peer_plagiarised_words": [],
                "web_plagiarism_percentage": 5.0,
                "web_sources": [{"url": "https://docs.python.org", "title": "Python Docs", "snippet": "bisect", "match_pct": 5.0}],
                "criteria_evaluations": [
                    {"criterion_name": "Correctness", "score": 19.0, "max": 20.0, "justification": "Accurate", "tier_name": "Exemplary", "evidence": ["mid = (lo + hi) // 2"], "confidence": 0.95},
                    {"criterion_name": "Clarity", "score": 9.0, "max": 10.0, "justification": "Readable", "tier_name": "Proficient", "evidence": ["while lo <= hi"], "confidence": 0.9},
                ],
            }
        return {"success": False, "score": None, "error": "Simulated Gemini error"}

    with (
        patch("app.workers.evaluation_tasks.gemini_service.evaluate_with_phase5_prompt", side_effect=fake_phase5),
        patch("app.workers.evaluation_tasks.vector_service.ensure_collection", return_value=None),
    ):
        batch_res = run_evaluation_batch_logic(
            job_id="job_e2e_pipe",
            assignment_id=assign_id,
        )

    assert batch_res["status"] == "SUCCESS"

    # 3. Fetch Table via GET /api/v1/assignments/{assignment_id}/submissions
    table_res = client.get(f"/api/v1/assignments/{assign_id}/submissions", headers=headers)
    assert table_res.status_code == 200, table_res.text
    rows = {r["id"]: r for r in table_res.json()}
    assert len(rows) == 2

    assert rows[sub1_id]["status"] == "graded"
    assert rows[sub1_id]["score"] == 28.0
    assert rows[sub1_id]["max_score"] == 30.0
    assert rows[sub1_id]["ai_content"] == 12.5
    assert rows[sub1_id]["web_plagiarism"] == 5.0
    assert rows[sub1_id]["feedback"] == "Clean O(log n) binary search."

    assert rows[sub2_id]["status"] == "grading_failed"
    assert rows[sub2_id]["score"] is None
    assert rows[sub2_id]["ai_content"] is None

    # 4. Clean Delete (Permanent delete cascades Assignment -> Submissions -> DraftGrades + Storage file)
    with patch("app.services.supabase_service.supabase_service.delete_file_from_storage", wraps=lambda p: os.path.isfile(p) and (os.remove(p) or True)) as del_mock:
        perm_res = client.delete(f"/api/v1/trash/permanent/Assignment/{assign_id}", headers=headers)
        assert perm_res.status_code == 200, perm_res.text
        assert del_mock.called

    assert not dummy_file.exists()

    db = SessionLocal()
    try:
        assert db.query(Assignment).filter(Assignment.id == assign_id).first() is None
        assert db.query(Submission).filter(Submission.assignment_id == assign_id).count() == 0
        assert db.query(DraftGrade).filter(DraftGrade.submission_id.in_([sub1_id, sub2_id])).count() == 0
        db.query(BatchJob).filter(BatchJob.id == "job_e2e_pipe").delete()
        db.query(RubricCriterion).filter(RubricCriterion.rubric_id == rubric_id).delete()
        db.query(Rubric).filter(Rubric.id == rubric_id).delete()
        db.query(Course).filter(Course.id == course_id).delete()
        db.commit()
    finally:
        db.close()


def test_phase5_tier_resolution_compound_uuid_and_prefix_normalization(caplog):
    """Ensure <uuid>_tier_<n> matches DB levels without 'id' and any '_tier_<n>' prefix normalizes cleanly."""
    crit_uuid_1 = "1925cc75-ac2a-46b8-a64e-ddb42db6a084"
    crit_uuid_2 = "7c88d910-bb12-40a1-9e11-aaabbbccc111"
    rubric = [
        {
            "id": crit_uuid_1,
            "name": "Correctness",
            "weight": 50.0,
            # DB levels stored without explicit 'id' keys (just like rubrics.py inserts)
            "levels": [
                {"level_name": "Exemplary", "points": 20.0, "description": "Complete"},
                {"level_name": "Proficient", "points": 16.0, "description": "Minor gaps"},
                {"level_name": "Developing", "points": 12.0, "description": "Basic"},
                {"level_name": "Beginning", "points": 6.0, "description": "Incomplete"},
            ],
        },
        {
            "id": crit_uuid_2,
            "name": "Modularity",
            "weight": 50.0,
            # DB levels with explicit UUID tier IDs where model still responds with '<prefix>_tier_2'
            "levels": [
                {"id": "tier-uuid-a", "level_name": "Exemplary", "points": 20.0, "description": "Modular"},
                {"id": "tier-uuid-b", "level_name": "Proficient", "points": 16.0, "description": "Clean"},
                {"id": "tier-uuid-c", "level_name": "Developing", "points": 12.0, "description": "Okay"},
                {"id": "tier-uuid-d", "level_name": "Beginning", "points": 6.0, "description": "Monolithic"},
            ],
        },
    ]

    interaction_json = {
        "readable": True,
        "prompt_injection_detected": False,
        "criteria": [
            {
                "criterion_id": crit_uuid_1,
                "tier_id": f"{crit_uuid_1}_tier_3",
                "confidence": 0.95,
                "justification": "Matches Developing tier.",
                "evidence": ["partial implementation"],
            },
            {
                "criterion_id": crit_uuid_2,
                "tier_id": "some-other-prefix_tier_2",
                "confidence": 0.90,
                "justification": "Matches Proficient tier.",
                "evidence": ["separate helper"],
            },
        ],
        "overall_feedback": "Solid attempt.",
        "strengths": ["Clear functions"],
        "improvements": ["Handle edge cases"],
        "flags": [],
        "ai_plagiarism_percentage": 5.0,
        "ai_likelihood_rating": "Low",
        "ai_plagiarised_words": [],
        "peer_plagiarism_percentage": 0.0,
        "peer_plagiarised_words": [],
    }

    captured_prompts = []

    class FakeInteractions:
        def create(self, **kwargs):
            captured_prompts.append(kwargs.get("input", ""))
            return SimpleNamespace(output_text=json.dumps(interaction_json), steps=[])

    fake_client = SimpleNamespace(interactions=FakeInteractions())

    with caplog.at_level("WARNING"):
        with patch.object(gemini_service, "client", fake_client):
            res = gemini_service.evaluate_with_phase5_prompt(
                submission_text="def solve(): return 42",
                rubric_criteria=rubric,
                max_score=40.0,
            )

    assert f"Tier ID '{crit_uuid_1}_tier_3'" in captured_prompts[0]
    assert res["score"] == 28.0  # 12.0 (tier 3) + 16.0 (tier 2)
    assert res["criteria_evaluations"][0]["tier_id"] == f"{crit_uuid_1}_tier_3"
    assert res["criteria_evaluations"][0]["tier_points"] == 12.0
    assert res["criteria_evaluations"][1]["tier_id"] == "tier-uuid-b"
    assert res["criteria_evaluations"][1]["tier_points"] == 16.0
    assert not any("unrecognized tier" in rec.message for rec in caplog.records)


def test_phase5_tier_resolution_genuine_mismatch_logs_expected_keys(caplog):
    """Genuine unrecognized tier logs expected keys vs received value and picks lowest tier."""
    crit_uuid = "crit-abc-123"
    rubric = [
        {
            "id": crit_uuid,
            "name": "Clarity",
            "weight": 100.0,
            "levels": [
                {"id": f"{crit_uuid}_tier_1", "level_name": "High", "points": 10.0},
                {"id": f"{crit_uuid}_tier_2", "level_name": "Low", "points": 2.0},
            ],
        }
    ]
    interaction_json = {
        "readable": True,
        "prompt_injection_detected": False,
        "criteria": [
            {
                "criterion_id": crit_uuid,
                "tier_id": "invalid_tier_99",
                "confidence": 0.9,
                "justification": "N/A",
                "evidence": ["x"],
            }
        ],
        "overall_feedback": "Check manually.",
        "strengths": [],
        "improvements": [],
        "flags": [],
        "ai_plagiarism_percentage": 0.0,
        "ai_likelihood_rating": "Low",
        "ai_plagiarised_words": [],
        "peer_plagiarism_percentage": 0.0,
        "peer_plagiarised_words": [],
    }
    fake_client = SimpleNamespace(
        interactions=SimpleNamespace(
            create=lambda **kw: SimpleNamespace(output_text=json.dumps(interaction_json), steps=[])
        )
    )

    with caplog.at_level("WARNING"):
        with patch.object(gemini_service, "client", fake_client):
            res = gemini_service.evaluate_with_phase5_prompt(
                submission_text="Sample text",
                rubric_criteria=rubric,
                max_score=10.0,
            )

    assert res["score"] == 2.0
    warn_msgs = [r.message for r in caplog.records if "unrecognized tier" in r.message]
    assert len(warn_msgs) == 1
    assert f"'{crit_uuid}_tier_1'" in warn_msgs[0]
    assert f"'{crit_uuid}_tier_2'" in warn_msgs[0]
    assert "got 'invalid_tier_99'" in warn_msgs[0]


