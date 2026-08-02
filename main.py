from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from db import get_conn, dict_cursor
from auth import (
    hash_password,
    verify_password,
    create_token,
    get_current_user,
    require_admin,
)

app = FastAPI(title="MPSC Study API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["*"],
)


# ============================================================
# Legacy: MPSC Old Questions bank (unchanged — do not break the
# existing frontend module that reads this).
# ============================================================

def row_to_paper(r):
    return {
        "id": r["id"],
        "examType": r["exam_type"],
        "examName": r["exam_name"],
        "post": r["post"],
        "paperNumber": r["paper_number"],
        "paperSubject": r["paper_subject"],
        "year": r["year"],
        "sourceFile": r["source_file"],
    }


def row_to_question(r):
    return {
        "id": r["id"],
        "subject": r["subject"],
        "topic": r["topic"],
        "topicLabel": r["topic_label"],
        "difficulty": r["difficulty"],
        "question": r["question"],
        "options": r["options"],
        "answerIndex": r["answer_index"],
        "explanation": r["explanation"],
        "source": r["source"],
        "year": r["year"],
        "tags": r["tags"],
        "paperId": r["paper_id"],
    }


class LegacyReportIn(BaseModel):
    questionId: str
    issueType: str
    notes: str = ""
    questionText: str = ""
    examName: Optional[str] = None
    examType: Optional[str] = None
    post: Optional[str] = None


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/mpsc/bank")
def get_bank():
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT * FROM papers ORDER BY year DESC")
        papers = [row_to_paper(r) for r in cur.fetchall()]
        cur.execute("SELECT * FROM questions ORDER BY id")
        questions = [row_to_question(r) for r in cur.fetchall()]
        return {"papers": papers, "questions": questions}
    finally:
        conn.close()


@app.post("/api/mpsc/report")
def submit_legacy_report(report: LegacyReportIn):
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO reports (question_id, issue_type, notes, question_text, exam_name, exam_type, post) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (report.questionId, report.issueType, report.notes, report.questionText,
             report.examName, report.examType, report.post),
        )
        report_id = cur.fetchone()[0]
        conn.commit()
        return {"status": "ok", "reportId": report_id}
    finally:
        conn.close()


@app.get("/api/mpsc/reports")
def list_legacy_reports():
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT * FROM reports ORDER BY created_at DESC LIMIT 200")
        return {"reports": [dict(r) for r in cur.fetchall()]}
    finally:
        conn.close()


# ============================================================
# Auth
# ============================================================

class LoginIn(BaseModel):
    username: str
    password: str


def user_public(u: dict) -> dict:
    return {"id": u["id"], "username": u["username"], "role": u["role"], "displayName": u.get("display_name")}


@app.post("/api/auth/login")
def login(body: LoginIn):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT * FROM users WHERE username = %s", (body.username,))
        user = cur.fetchone()
        if not user or not verify_password(body.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid username or password")
        token = create_token(user)
        return {"token": token, "user": user_public(user)}
    finally:
        conn.close()


@app.get("/api/auth/me")
def me(user: dict = Depends(get_current_user)):
    return user_public(user)


# ============================================================
# Question reports (complaints) — bank-agnostic: bank_id + question_id
# identify a question across ANY bank, not just the ones stored in
# Postgres. Any logged-in user can file one; only admins resolve them.
# ============================================================

class ReportIn(BaseModel):
    bankId: str
    questionId: str
    issueType: str
    suggestedAnswerIndex: Optional[int] = None
    message: str = ""


def report_public(r: dict) -> dict:
    return {
        "id": r["id"],
        "bankId": r["bank_id"],
        "questionId": r["question_id"],
        "issueType": r["issue_type"],
        "suggestedAnswerIndex": r["suggested_answer_index"],
        "message": r["message"],
        "status": r["status"],
        "adminNote": r["admin_note"],
        "reviewedBy": r.get("reviewed_by_username"),
        "reviewedAt": r["reviewed_at"].isoformat() if r["reviewed_at"] else None,
        "createdAt": r["created_at"].isoformat() if r["created_at"] else None,
        "username": r.get("username"),
    }


@app.post("/api/questions/report")
def submit_report(body: ReportIn, user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "INSERT INTO question_reports (bank_id, question_id, user_id, issue_type, suggested_answer_index, message) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (body.bankId, body.questionId, user["id"], body.issueType, body.suggestedAnswerIndex, body.message),
        )
        row = cur.fetchone()
        conn.commit()
        return report_public(row)
    finally:
        conn.close()


@app.get("/api/questions/my-reports")
def my_reports(bankId: Optional[str] = None, user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        base = (
            "SELECT r.*, ru.username AS reviewed_by_username "
            "FROM question_reports r LEFT JOIN users ru ON ru.id = r.reviewed_by "
            "WHERE r.user_id = %s"
        )
        if bankId:
            cur.execute(base + " AND r.bank_id = %s ORDER BY r.created_at DESC", (user["id"], bankId))
        else:
            cur.execute(base + " ORDER BY r.created_at DESC", (user["id"],))
        return {"reports": [report_public(dict(r)) for r in cur.fetchall()]}
    finally:
        conn.close()


# ============================================================
# Corrections — admin-authored overrides, publicly readable so the
# frontend can overlay them on top of the static bundled answer.
# ============================================================

@app.get("/api/questions/corrections")
def get_corrections(bankId: str):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "SELECT question_id, corrected_answer_index, corrected_explanation, corrected_note, "
            "corrected_stem, corrected_options, updated_at "
            "FROM question_corrections WHERE bank_id = %s",
            (bankId,),
        )
        out = {}
        for r in cur.fetchall():
            out[r["question_id"]] = {
                "answerIndex": r["corrected_answer_index"],
                "explanation": r["corrected_explanation"],
                "note": r["corrected_note"],
                "stem": r["corrected_stem"],
                "options": r["corrected_options"],
                "updatedAt": r["updated_at"].isoformat() if r["updated_at"] else None,
            }
        return out
    finally:
        conn.close()


# ============================================================
# Comments — public thread per question.
# ============================================================

class CommentIn(BaseModel):
    bankId: str
    questionId: str
    body: str


@app.get("/api/questions/comments")
def list_comments(bankId: str, questionId: str):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "SELECT c.id, c.body, c.created_at, u.username, u.display_name "
            "FROM question_comments c JOIN users u ON u.id = c.user_id "
            "WHERE c.bank_id = %s AND c.question_id = %s ORDER BY c.created_at ASC",
            (bankId, questionId),
        )
        return {
            "comments": [
                {
                    "id": r["id"],
                    "body": r["body"],
                    "createdAt": r["created_at"].isoformat(),
                    "username": r["username"],
                    "displayName": r["display_name"],
                }
                for r in cur.fetchall()
            ]
        }
    finally:
        conn.close()


@app.post("/api/questions/comments")
def add_comment(body: CommentIn, user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "INSERT INTO question_comments (bank_id, question_id, user_id, body) VALUES (%s, %s, %s, %s) "
            "RETURNING id, body, created_at",
            (body.bankId, body.questionId, user["id"], body.body),
        )
        row = cur.fetchone()
        conn.commit()
        return {
            "id": row["id"],
            "body": row["body"],
            "createdAt": row["created_at"].isoformat(),
            "username": user["username"],
            "displayName": user.get("display_name"),
        }
    finally:
        conn.close()


# ============================================================
# Personal notes — private, one per (user, bank, question).
# ============================================================

class NoteIn(BaseModel):
    bankId: str
    questionId: str
    note: str


@app.get("/api/questions/notes")
def get_note(bankId: str, questionId: str, user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "SELECT note, updated_at FROM question_notes WHERE user_id = %s AND bank_id = %s AND question_id = %s",
            (user["id"], bankId, questionId),
        )
        row = cur.fetchone()
        if not row:
            return {"note": "", "updatedAt": None}
        return {"note": row["note"], "updatedAt": row["updated_at"].isoformat()}
    finally:
        conn.close()


@app.put("/api/questions/notes")
def upsert_note(body: NoteIn, user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO question_notes (user_id, bank_id, question_id, note, updated_at) "
            "VALUES (%s, %s, %s, %s, now()) "
            "ON CONFLICT (user_id, bank_id, question_id) DO UPDATE SET note = EXCLUDED.note, updated_at = now()",
            (user["id"], body.bankId, body.questionId, body.note),
        )
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


# ============================================================
# Progress — per-user mock test attempt history.
# ============================================================

class MockAttemptIn(BaseModel):
    bankId: str
    testLabel: str = ""
    total: int
    correct: int
    wrong: int
    unattempted: int
    score: float


@app.post("/api/progress/mock-attempt")
def record_attempt(body: MockAttemptIn, user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO mock_attempts (user_id, bank_id, test_label, total, correct, wrong, unattempted, score) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (user["id"], body.bankId, body.testLabel, body.total, body.correct, body.wrong, body.unattempted, body.score),
        )
        attempt_id = cur.fetchone()[0]
        conn.commit()
        return {"status": "ok", "attemptId": attempt_id}
    finally:
        conn.close()


@app.get("/api/progress/history")
def get_history(bankId: Optional[str] = None, user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        if bankId:
            cur.execute(
                "SELECT * FROM mock_attempts WHERE user_id = %s AND bank_id = %s ORDER BY taken_at DESC LIMIT 200",
                (user["id"], bankId),
            )
        else:
            cur.execute(
                "SELECT * FROM mock_attempts WHERE user_id = %s ORDER BY taken_at DESC LIMIT 200",
                (user["id"],),
            )
        rows = cur.fetchall()
        return {
            "attempts": [
                {
                    "id": r["id"],
                    "bankId": r["bank_id"],
                    "testLabel": r["test_label"],
                    "total": r["total"],
                    "correct": r["correct"],
                    "wrong": r["wrong"],
                    "unattempted": r["unattempted"],
                    "score": float(r["score"]),
                    "takenAt": r["taken_at"].isoformat(),
                }
                for r in rows
            ]
        }
    finally:
        conn.close()


# ============================================================
# Admin — bulk triage of reports, and per-question corrections.
# ============================================================

@app.get("/api/admin/reports")
def admin_list_reports(status: Optional[str] = None, bankId: Optional[str] = None, admin: dict = Depends(require_admin)):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        clauses = []
        params: List = []
        if status:
            clauses.append("r.status = %s")
            params.append(status)
        if bankId:
            clauses.append("r.bank_id = %s")
            params.append(bankId)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur.execute(
            f"SELECT r.*, u.username, ru.username AS reviewed_by_username "
            f"FROM question_reports r "
            f"JOIN users u ON u.id = r.user_id "
            f"LEFT JOIN users ru ON ru.id = r.reviewed_by "
            f"{where} ORDER BY r.created_at DESC LIMIT 500",
            params,
        )
        return {"reports": [report_public(dict(r)) for r in cur.fetchall()]}
    finally:
        conn.close()


class BulkStatusIn(BaseModel):
    ids: List[int]
    status: str  # 'accepted' | 'rejected'
    adminNote: str = ""


@app.post("/api/admin/reports/bulk-status")
def admin_bulk_status(body: BulkStatusIn, admin: dict = Depends(require_admin)):
    if body.status not in ("accepted", "rejected"):
        raise HTTPException(status_code=400, detail="status must be 'accepted' or 'rejected'")
    if not body.ids:
        return {"updated": 0}
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE question_reports SET status = %s, admin_note = %s, reviewed_by = %s, reviewed_at = now() "
            "WHERE id = ANY(%s)",
            (body.status, body.adminNote, admin["id"], body.ids),
        )
        updated = cur.rowcount
        conn.commit()
        return {"updated": updated}
    finally:
        conn.close()


class CorrectionIn(BaseModel):
    bankId: str
    questionId: str
    correctedAnswerIndex: Optional[int] = None
    correctedExplanation: Optional[str] = None
    correctedNote: Optional[str] = None
    correctedStem: Optional[str] = None
    correctedOptions: Optional[List[str]] = None
    reportIds: List[int] = []
    adminNote: str = ""


@app.post("/api/admin/corrections")
def admin_upsert_correction(body: CorrectionIn, admin: dict = Depends(require_admin)):
    import json as _json
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO question_corrections "
            "(bank_id, question_id, corrected_answer_index, corrected_explanation, corrected_note, "
            "corrected_stem, corrected_options, updated_by, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now()) "
            "ON CONFLICT (bank_id, question_id) DO UPDATE SET "
            "corrected_answer_index = EXCLUDED.corrected_answer_index, "
            "corrected_explanation = EXCLUDED.corrected_explanation, "
            "corrected_note = EXCLUDED.corrected_note, "
            "corrected_stem = EXCLUDED.corrected_stem, "
            "corrected_options = EXCLUDED.corrected_options, "
            "updated_by = EXCLUDED.updated_by, updated_at = now()",
            (body.bankId, body.questionId, body.correctedAnswerIndex, body.correctedExplanation,
             body.correctedNote, body.correctedStem,
             _json.dumps(body.correctedOptions) if body.correctedOptions is not None else None,
             admin["id"]),
        )
        if body.reportIds:
            cur.execute(
                "UPDATE question_reports SET status = 'accepted', admin_note = %s, reviewed_by = %s, reviewed_at = now() "
                "WHERE id = ANY(%s)",
                (body.adminNote, admin["id"], body.reportIds),
            )
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


@app.get("/api/admin/users")
def admin_list_users(admin: dict = Depends(require_admin)):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT id, username, role, display_name, created_at FROM users ORDER BY created_at ASC")
        return {
            "users": [
                {
                    "id": r["id"], "username": r["username"], "role": r["role"],
                    "displayName": r["display_name"], "createdAt": r["created_at"].isoformat(),
                }
                for r in cur.fetchall()
            ]
        }
    finally:
        conn.close()
