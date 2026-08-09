import json as _json
from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from db import get_conn, dict_cursor
from auth import (
    hash_password,
    verify_password,
    create_token,
    get_current_user,
    require_cap,
    has_cap,
    capabilities_for,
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
        "type": r.get("type", "mcq"),
        "question": r["question"],
        "options": r["options"],
        "answerIndex": r["answer_index"],
        "explanation": r["explanation"],
        "source": r["source"],
        # 88.5% of questions have a NULL year of their own and rely entirely
        # on their paper's year — callers that joined papers and selected
        # COALESCE(p.year, q.year) AS effective_year get that value here;
        # callers that didn't (the legacy /api/mpsc/bank dump) fall back to
        # the raw column, unchanged.
        "year": r.get("effective_year", r["year"]),
        "tags": r["tags"],
        "paperId": r["paper_id"],
        "subparts": r.get("subparts"),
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


@app.get("/api/mpsc/papers")
def list_bank_papers():
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "SELECT p.*, COALESCE(qc.n, 0) AS question_count FROM papers p "
            "LEFT JOIN (SELECT paper_id, count(*) AS n FROM questions WHERE paper_id IS NOT NULL GROUP BY paper_id) qc "
            "ON qc.paper_id = p.id ORDER BY p.year DESC"
        )
        return {"papers": [{**row_to_paper(r), "questionCount": r["question_count"]} for r in cur.fetchall()]}
    finally:
        conn.close()


# ---- Server-side filtering/pagination for the Question Bank (Phase 4).
# The full-dump /api/mpsc/bank above is kept working unchanged for whatever
# still depends on it; everything below is additive.

_QUESTIONS_FROM = "FROM questions q LEFT JOIN papers p ON p.id = q.paper_id"


def _question_filters(examType, post, year, paperId, subject, difficulty, qtype, search):
    """LEFT JOIN (not inner) + COALESCE(p.year, q.year) matter here: ~2,324
    questions have no paper_id, and must stay visible under a year filter
    (via their own q.year) while correctly dropping out of any examType/post
    filter (paper-less rows have no p.exam_type/p.post to match)."""
    clauses, params = [], []
    if examType:
        clauses.append("p.exam_type = ANY(%s)")
        params.append(examType)
    if post:
        clauses.append("p.post = ANY(%s)")
        params.append(post)
    if year:
        clauses.append("COALESCE(p.year, q.year) = ANY(%s)")
        params.append(year)
    if paperId:
        clauses.append("q.paper_id = ANY(%s)")
        params.append(paperId)
    if subject:
        clauses.append("q.subject = ANY(%s)")
        params.append(subject)
    if difficulty:
        clauses.append("q.difficulty = ANY(%s)")
        params.append(difficulty)
    if qtype:
        clauses.append("q.type = ANY(%s)")
        params.append(qtype)
    if search:
        clauses.append("q.search @@ plainto_tsquery('english', %s)")
        params.append(search)
    return clauses, params


_SORT_MAP = {
    "year": "COALESCE(p.year, q.year)",
    "difficulty": "CASE q.difficulty WHEN 'easy' THEN 0 WHEN 'medium' THEN 1 WHEN 'hard' THEN 2 ELSE 3 END",
    "question": "q.question",
    "id": "q.id",
}


@app.get("/api/mpsc/questions")
def list_bank_questions(
    examType: Optional[List[str]] = Query(None),
    post: Optional[List[str]] = Query(None),
    year: Optional[List[int]] = Query(None),
    paperId: Optional[List[str]] = Query(None),
    subject: Optional[List[str]] = Query(None),
    difficulty: Optional[List[str]] = Query(None),
    type: Optional[List[str]] = Query(None),
    search: Optional[str] = None,
    sortBy: str = "year",
    sortDir: str = "desc",
    limit: int = 25,
    offset: int = 0,
):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        clauses, params = _question_filters(examType, post, year, paperId, subject, difficulty, type, search)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order_col = _SORT_MAP.get(sortBy, _SORT_MAP["year"])
        dir_sql = "ASC" if sortDir == "asc" else "DESC"
        limit_c = max(1, min(limit, 100))
        offset_c = max(0, offset)
        cur.execute(f"SELECT count(*) AS n {_QUESTIONS_FROM} {where}", params)
        total = cur.fetchone()["n"]
        cur.execute(
            # NULLS LAST regardless of direction — Postgres defaults to NULLS
            # FIRST on DESC, which would otherwise surface the ~2,324
            # paper-less/year-less orphan questions ahead of every real,
            # dated question on the default (year desc) sort.
            f"SELECT q.*, COALESCE(p.year, q.year) AS effective_year {_QUESTIONS_FROM} {where} "
            f"ORDER BY {order_col} {dir_sql} NULLS LAST, q.id LIMIT %s OFFSET %s",
            params + [limit_c, offset_c],
        )
        return {"total": total, "questions": [row_to_question(r) for r in cur.fetchall()]}
    finally:
        conn.close()


_FACET_DIMENSIONS = {
    "examType": "p.exam_type",
    "post": "p.post",
    "year": "COALESCE(p.year, q.year)",
    "paperId": "q.paper_id",
    "subject": "q.subject",
    "difficulty": "q.difficulty",
    "type": "q.type",
}


@app.get("/api/mpsc/questions/facets")
def bank_question_facets(
    examType: Optional[List[str]] = Query(None),
    post: Optional[List[str]] = Query(None),
    year: Optional[List[int]] = Query(None),
    paperId: Optional[List[str]] = Query(None),
    subject: Optional[List[str]] = Query(None),
    difficulty: Optional[List[str]] = Query(None),
    type: Optional[List[str]] = Query(None),
    search: Optional[str] = None,
):
    active = {
        "examType": examType, "post": post, "year": year, "paperId": paperId,
        "subject": subject, "difficulty": difficulty, "type": type,
    }
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        out = {}
        for dim, expr in _FACET_DIMENSIONS.items():
            others = {k: v for k, v in active.items() if k != dim}
            clauses, params = _question_filters(
                others.get("examType"), others.get("post"), others.get("year"), others.get("paperId"),
                others.get("subject"), others.get("difficulty"), others.get("type"), search,
            )
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            cur.execute(f"SELECT {expr} AS v, count(*) AS n {_QUESTIONS_FROM} {where} GROUP BY {expr}", params)
            out[dim] = {str(r["v"]): r["n"] for r in cur.fetchall() if r["v"] is not None}
        return out
    finally:
        conn.close()


@app.get("/api/mpsc/questions/sample")
def sample_bank_questions(
    examType: Optional[List[str]] = Query(None),
    post: Optional[List[str]] = Query(None),
    year: Optional[List[int]] = Query(None),
    paperId: Optional[List[str]] = Query(None),
    subject: Optional[List[str]] = Query(None),
    difficulty: Optional[List[str]] = Query(None),
    type: Optional[List[str]] = Query(None),
    search: Optional[str] = None,
    count: int = 25,
):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        clauses, params = _question_filters(examType, post, year, paperId, subject, difficulty, type or ["mcq"], search)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        count_c = max(1, min(count, 100))
        cur.execute(
            f"SELECT q.*, COALESCE(p.year, q.year) AS effective_year {_QUESTIONS_FROM} {where} ORDER BY random() LIMIT %s",
            params + [count_c],
        )
        return {"questions": [row_to_question(r) for r in cur.fetchall()]}
    finally:
        conn.close()


@app.get("/api/mpsc/questions/{questionId}")
def get_bank_question(questionId: str):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "SELECT q.*, COALESCE(p.year, q.year) AS effective_year "
            "FROM questions q LEFT JOIN papers p ON p.id = q.paper_id WHERE q.id = %s",
            (questionId,),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="question not found")
        return row_to_question(row)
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
    return {**user_public(user), "capabilities": capabilities_for(user["role"])}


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
    # Free-text suggested fix — for descriptive questions/sub-parts, which
    # have no answer index to suggest.
    suggestedText: Optional[str] = None
    # Which lettered sub-part (a..z) this flag targets, if any.
    subpartLabel: Optional[str] = None
    message: str = ""


def report_public(r: dict) -> dict:
    return {
        "id": r["id"],
        "bankId": r["bank_id"],
        "questionId": r["question_id"],
        "issueType": r["issue_type"],
        "suggestedAnswerIndex": r["suggested_answer_index"],
        "suggestedText": r.get("suggested_text"),
        "subpartLabel": r.get("subpart_label"),
        "message": r["message"],
        "status": r["status"],
        "adminNote": r["admin_note"],
        "reviewedBy": r.get("reviewed_by_username"),
        "reviewedAt": r["reviewed_at"].isoformat() if r["reviewed_at"] else None,
        "createdAt": r["created_at"].isoformat() if r["created_at"] else None,
        "username": r.get("username"),
    }


@app.post("/api/questions/report")
def submit_report(body: ReportIn, user: dict = Depends(require_cap("report.create"))):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "INSERT INTO question_reports "
            "(bank_id, question_id, user_id, issue_type, suggested_answer_index, suggested_text, subpart_label, message) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
            (body.bankId, body.questionId, user["id"], body.issueType, body.suggestedAnswerIndex,
             body.suggestedText, body.subpartLabel, body.message),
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
            "corrected_stem, corrected_options, corrected_subparts, updated_at "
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
                "subparts": r["corrected_subparts"],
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
    # One level of reply — the comment being replied to, if any.
    parentId: Optional[int] = None


class CommentPatchIn(BaseModel):
    body: str


def comment_public(r: dict) -> dict:
    return {
        "id": r["id"],
        "body": r["body"],
        "createdAt": r["created_at"].isoformat(),
        "updatedAt": r["updated_at"].isoformat() if r.get("updated_at") else None,
        "username": r["username"],
        "displayName": r.get("display_name"),
        "parentId": r.get("parent_id"),
        "isPinned": r.get("is_pinned", False),
    }


@app.get("/api/questions/comments")
def list_comments(bankId: str, questionId: str):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "SELECT c.id, c.body, c.created_at, c.updated_at, c.parent_id, c.is_pinned, u.username, u.display_name "
            "FROM question_comments c JOIN users u ON u.id = c.user_id "
            "WHERE c.bank_id = %s AND c.question_id = %s AND c.deleted_at IS NULL "
            "ORDER BY c.is_pinned DESC, c.created_at ASC",
            (bankId, questionId),
        )
        return {"comments": [comment_public(dict(r)) for r in cur.fetchall()]}
    finally:
        conn.close()


@app.post("/api/questions/comments")
def add_comment(body: CommentIn, user: dict = Depends(require_cap("comment.create"))):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "INSERT INTO question_comments (bank_id, question_id, user_id, body, parent_id) VALUES (%s, %s, %s, %s, %s) "
            "RETURNING id, body, created_at, updated_at, parent_id, is_pinned",
            (body.bankId, body.questionId, user["id"], body.body, body.parentId),
        )
        row = dict(cur.fetchone())
        conn.commit()
        row["username"] = user["username"]
        row["display_name"] = user.get("display_name")
        return comment_public(row)
    finally:
        conn.close()


@app.patch("/api/questions/comments/{comment_id}")
def edit_comment(comment_id: int, body: CommentPatchIn, user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT * FROM question_comments WHERE id = %s AND deleted_at IS NULL", (comment_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Comment not found")
        if row["user_id"] != user["id"] and not has_cap(user["role"], "comment.moderate"):
            raise HTTPException(status_code=403, detail="Not your comment")
        cur2 = conn.cursor()
        cur2.execute("UPDATE question_comments SET body = %s, updated_at = now() WHERE id = %s", (body.body, comment_id))
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


@app.delete("/api/questions/comments/{comment_id}")
def delete_comment(comment_id: int, user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT * FROM question_comments WHERE id = %s AND deleted_at IS NULL", (comment_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Comment not found")
        is_owner = row["user_id"] == user["id"]
        is_moderator = has_cap(user["role"], "comment.moderate")
        if not is_owner and not is_moderator:
            raise HTTPException(status_code=403, detail="Not your comment")
        cur2 = conn.cursor()
        cur2.execute("UPDATE question_comments SET deleted_at = now() WHERE id = %s", (comment_id,))
        if is_moderator and not is_owner:
            cur2.execute(
                "INSERT INTO question_audit_log (bank_id, question_id, action, actor_id, before, note) "
                "VALUES (%s, %s, 'comment_deleted', %s, %s, %s)",
                (row["bank_id"], row["question_id"], user["id"], _json.dumps({"body": row["body"]}), "Deleted via moderation"),
            )
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


@app.post("/api/questions/comments/{comment_id}/pin")
def pin_comment(comment_id: int, actor: dict = Depends(require_cap("comment.moderate"))):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT * FROM question_comments WHERE id = %s AND deleted_at IS NULL", (comment_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Comment not found")
        new_pinned = not row["is_pinned"]
        cur2 = conn.cursor()
        cur2.execute("UPDATE question_comments SET is_pinned = %s WHERE id = %s", (new_pinned, comment_id))
        cur2.execute(
            "INSERT INTO question_audit_log (bank_id, question_id, action, actor_id, before, after) "
            "VALUES (%s, %s, 'comment_pinned', %s, %s, %s)",
            (row["bank_id"], row["question_id"], actor["id"],
             _json.dumps({"isPinned": row["is_pinned"]}), _json.dumps({"isPinned": new_pinned})),
        )
        conn.commit()
        return {"status": "ok", "isPinned": new_pinned}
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
def upsert_note(body: NoteIn, user: dict = Depends(require_cap("note.write"))):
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
def record_attempt(body: MockAttemptIn, user: dict = Depends(require_cap("attempt.write"))):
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
def admin_list_reports(
    status: Optional[str] = None,
    bankId: Optional[str] = None,
    issueType: Optional[List[str]] = Query(None),
    search: Optional[str] = None,
    fromDate: Optional[str] = None,
    toDate: Optional[str] = None,
    hasSuggestion: Optional[bool] = None,
    subpartLabel: Optional[str] = None,
    sort: str = "newest",
    limit: int = 100,
    offset: int = 0,
    actor: dict = Depends(require_cap("report.reject")),
):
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
        if issueType:
            clauses.append("r.issue_type = ANY(%s)")
            params.append(issueType)
        if search:
            clauses.append("(r.message ILIKE %s OR u.username ILIKE %s)")
            like = f"%{search}%"
            params.extend([like, like])
        if fromDate:
            clauses.append("r.created_at >= %s")
            params.append(fromDate)
        if toDate:
            clauses.append("r.created_at <= %s")
            params.append(toDate)
        if hasSuggestion is not None:
            if hasSuggestion:
                clauses.append("(r.suggested_answer_index IS NOT NULL OR r.suggested_text IS NOT NULL)")
            else:
                clauses.append("(r.suggested_answer_index IS NULL AND r.suggested_text IS NULL)")
        if subpartLabel:
            clauses.append("r.subpart_label = %s")
            params.append(subpartLabel)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "r.created_at ASC" if sort == "oldest" else "r.created_at DESC"
        limit_c = max(1, min(limit, 500))
        offset_c = max(0, offset)
        cur.execute(
            f"SELECT r.*, u.username, ru.username AS reviewed_by_username "
            f"FROM question_reports r "
            f"JOIN users u ON u.id = r.user_id "
            f"LEFT JOIN users ru ON ru.id = r.reviewed_by "
            f"{where} ORDER BY {order} LIMIT %s OFFSET %s",
            params + [limit_c, offset_c],
        )
        return {"reports": [report_public(dict(r)) for r in cur.fetchall()]}
    finally:
        conn.close()


class BulkStatusIn(BaseModel):
    ids: List[int]
    status: str  # 'accepted' | 'rejected'
    adminNote: str = ""


@app.post("/api/admin/reports/bulk-status")
def admin_bulk_status(body: BulkStatusIn, actor: dict = Depends(get_current_user)):
    if body.status not in ("accepted", "rejected"):
        raise HTTPException(status_code=400, detail="status must be 'accepted' or 'rejected'")
    needed_cap = "report.accept" if body.status == "accepted" else "report.reject"
    if not has_cap(actor["role"], needed_cap):
        raise HTTPException(status_code=403, detail=f"missing capability: {needed_cap}")
    if not body.ids:
        return {"updated": 0}
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "SELECT id, bank_id, question_id, subpart_label, status FROM question_reports WHERE id = ANY(%s)",
            (body.ids,),
        )
        before_rows = {r["id"]: dict(r) for r in cur.fetchall()}

        cur2 = conn.cursor()
        cur2.execute(
            "UPDATE question_reports SET status = %s, admin_note = %s, reviewed_by = %s, reviewed_at = now() "
            "WHERE id = ANY(%s)",
            (body.status, body.adminNote, actor["id"], body.ids),
        )
        updated = cur2.rowcount
        for rid, before in before_rows.items():
            cur2.execute(
                "INSERT INTO question_audit_log (bank_id, question_id, subpart_label, action, actor_id, before, after, note) "
                "VALUES (%s, %s, %s, 'report_status', %s, %s, %s, %s)",
                (before["bank_id"], before["question_id"], before["subpart_label"], actor["id"],
                 _json.dumps({"status": before["status"]}),
                 _json.dumps({"status": body.status, "reportId": rid}), body.adminNote or None),
            )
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
    # Per-sub-part overrides for descriptive questions: [{label, text, modelAnswer}].
    correctedSubparts: Optional[List[dict]] = None
    # Which lettered sub-part this correction was made in response to, if any
    # (informational — the correction itself always covers the whole question).
    subpartLabel: Optional[str] = None
    reportIds: List[int] = []
    adminNote: str = ""


@app.post("/api/admin/corrections")
def admin_upsert_correction(body: CorrectionIn, actor: dict = Depends(require_cap("correction.write"))):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute(
            "SELECT corrected_answer_index, corrected_explanation, corrected_note, "
            "corrected_stem, corrected_options, corrected_subparts "
            "FROM question_corrections WHERE bank_id = %s AND question_id = %s",
            (body.bankId, body.questionId),
        )
        before_row = cur.fetchone()
        before = dict(before_row) if before_row else None

        cur2 = conn.cursor()
        cur2.execute(
            "INSERT INTO question_corrections "
            "(bank_id, question_id, corrected_answer_index, corrected_explanation, corrected_note, "
            "corrected_stem, corrected_options, corrected_subparts, updated_by, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now()) "
            "ON CONFLICT (bank_id, question_id) DO UPDATE SET "
            "corrected_answer_index = EXCLUDED.corrected_answer_index, "
            "corrected_explanation = EXCLUDED.corrected_explanation, "
            "corrected_note = EXCLUDED.corrected_note, "
            "corrected_stem = EXCLUDED.corrected_stem, "
            "corrected_options = EXCLUDED.corrected_options, "
            "corrected_subparts = EXCLUDED.corrected_subparts, "
            "updated_by = EXCLUDED.updated_by, updated_at = now()",
            (body.bankId, body.questionId, body.correctedAnswerIndex, body.correctedExplanation,
             body.correctedNote, body.correctedStem,
             _json.dumps(body.correctedOptions) if body.correctedOptions is not None else None,
             _json.dumps(body.correctedSubparts) if body.correctedSubparts is not None else None,
             actor["id"]),
        )

        after = {
            "correctedAnswerIndex": body.correctedAnswerIndex,
            "correctedExplanation": body.correctedExplanation,
            "correctedNote": body.correctedNote,
            "correctedStem": body.correctedStem,
            "correctedOptions": body.correctedOptions,
            "correctedSubparts": body.correctedSubparts,
        }
        cur2.execute(
            "INSERT INTO question_audit_log (bank_id, question_id, subpart_label, action, actor_id, before, after, note) "
            "VALUES (%s, %s, %s, 'correction', %s, %s, %s, %s)",
            (body.bankId, body.questionId, body.subpartLabel, actor["id"],
             _json.dumps(before) if before is not None else None, _json.dumps(after), body.adminNote or None),
        )

        if body.reportIds:
            cur.execute(
                "SELECT id, bank_id, question_id, subpart_label, status FROM question_reports WHERE id = ANY(%s)",
                (body.reportIds,),
            )
            report_before = {r["id"]: dict(r) for r in cur.fetchall()}
            cur2.execute(
                "UPDATE question_reports SET status = 'accepted', admin_note = %s, reviewed_by = %s, reviewed_at = now() "
                "WHERE id = ANY(%s)",
                (body.adminNote, actor["id"], body.reportIds),
            )
            for rid, rbefore in report_before.items():
                cur2.execute(
                    "INSERT INTO question_audit_log (bank_id, question_id, subpart_label, action, actor_id, before, after, note) "
                    "VALUES (%s, %s, %s, 'report_status', %s, %s, %s, %s)",
                    (rbefore["bank_id"], rbefore["question_id"], rbefore["subpart_label"], actor["id"],
                     _json.dumps({"status": rbefore["status"]}),
                     _json.dumps({"status": "accepted", "reportId": rid}), body.adminNote or None),
                )
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


@app.get("/api/admin/users")
def admin_list_users(actor: dict = Depends(require_cap("user.read"))):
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


# ============================================================
# Audit log — every correction, report-status change, and comment
# moderation action lands here. Single source of "who changed what,
# when" for the admin History tab.
# ============================================================

@app.get("/api/admin/audit-log")
def admin_audit_log(
    bankId: Optional[str] = None,
    questionId: Optional[str] = None,
    actorId: Optional[int] = None,
    action: Optional[str] = None,
    fromDate: Optional[str] = None,
    toDate: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    actor: dict = Depends(require_cap("audit.read")),
):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        clauses = []
        params: List = []
        if bankId:
            clauses.append("a.bank_id = %s")
            params.append(bankId)
        if questionId:
            clauses.append("a.question_id = %s")
            params.append(questionId)
        if actorId:
            clauses.append("a.actor_id = %s")
            params.append(actorId)
        if action:
            clauses.append("a.action = %s")
            params.append(action)
        if fromDate:
            clauses.append("a.created_at >= %s")
            params.append(fromDate)
        if toDate:
            clauses.append("a.created_at <= %s")
            params.append(toDate)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_c = max(1, min(limit, 500))
        offset_c = max(0, offset)
        cur.execute(
            f"SELECT a.*, u.username AS actor_username FROM question_audit_log a "
            f"JOIN users u ON u.id = a.actor_id "
            f"{where} ORDER BY a.created_at DESC LIMIT %s OFFSET %s",
            params + [limit_c, offset_c],
        )
        return {
            "entries": [
                {
                    "id": r["id"],
                    "bankId": r["bank_id"],
                    "questionId": r["question_id"],
                    "subpartLabel": r["subpart_label"],
                    "action": r["action"],
                    "actorId": r["actor_id"],
                    "actorUsername": r["actor_username"],
                    "before": r["before"],
                    "after": r["after"],
                    "note": r["note"],
                    "createdAt": r["created_at"].isoformat(),
                }
                for r in cur.fetchall()
            ]
        }
    finally:
        conn.close()


# ============================================================
# Admin — moderate/browse all comments across a bank.
# ============================================================

@app.get("/api/admin/comments")
def admin_list_comments(
    bankId: Optional[str] = None,
    search: Optional[str] = None,
    fromDate: Optional[str] = None,
    toDate: Optional[str] = None,
    pinned: Optional[bool] = None,
    limit: int = 100,
    offset: int = 0,
    actor: dict = Depends(require_cap("comment.moderate")),
):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        clauses = ["c.deleted_at IS NULL"]
        params: List = []
        if bankId:
            clauses.append("c.bank_id = %s")
            params.append(bankId)
        if search:
            clauses.append("c.body ILIKE %s")
            params.append(f"%{search}%")
        if fromDate:
            clauses.append("c.created_at >= %s")
            params.append(fromDate)
        if toDate:
            clauses.append("c.created_at <= %s")
            params.append(toDate)
        if pinned is not None:
            clauses.append("c.is_pinned = %s")
            params.append(pinned)
        where = f"WHERE {' AND '.join(clauses)}"
        limit_c = max(1, min(limit, 500))
        offset_c = max(0, offset)
        cur.execute(
            f"SELECT c.*, u.username, u.display_name FROM question_comments c "
            f"JOIN users u ON u.id = c.user_id {where} "
            f"ORDER BY c.created_at DESC LIMIT %s OFFSET %s",
            params + [limit_c, offset_c],
        )
        return {
            "comments": [
                {**comment_public(dict(r)), "bankId": r["bank_id"], "questionId": r["question_id"]}
                for r in cur.fetchall()
            ]
        }
    finally:
        conn.close()


# ============================================================
# Admin dashboard stats — headline counts + recent activity feed.
# ============================================================

@app.get("/api/admin/stats")
def admin_stats(actor: dict = Depends(require_cap("admin.stats"))):
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT bank_id, status, count(*) AS n FROM question_reports GROUP BY bank_id, status")
        by_bank_status = cur.fetchall()
        cur.execute("SELECT issue_type, count(*) AS n FROM question_reports GROUP BY issue_type")
        by_issue_type = cur.fetchall()
        cur.execute("SELECT count(*) AS n FROM question_comments WHERE deleted_at IS NULL")
        total_comments = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM question_corrections")
        total_corrections = cur.fetchone()["n"]
        cur.execute(
            "SELECT u.id, u.username, "
            "(SELECT count(*) FROM question_reports r WHERE r.user_id = u.id) AS reports_filed, "
            "(SELECT count(*) FROM question_comments c WHERE c.user_id = u.id AND c.deleted_at IS NULL) AS comments_posted, "
            "(SELECT count(*) FROM question_corrections cc WHERE cc.updated_by = u.id) AS corrections_authored "
            "FROM users u ORDER BY u.created_at ASC"
        )
        per_user = cur.fetchall()
        cur.execute(
            "SELECT a.*, u.username AS actor_username FROM question_audit_log a "
            "JOIN users u ON u.id = a.actor_id ORDER BY a.created_at DESC LIMIT 20"
        )
        recent_activity = [
            {
                "id": r["id"], "bankId": r["bank_id"], "questionId": r["question_id"],
                "subpartLabel": r["subpart_label"], "action": r["action"],
                "actorUsername": r["actor_username"], "note": r["note"],
                "createdAt": r["created_at"].isoformat(),
            }
            for r in cur.fetchall()
        ]
        return {
            "byBankStatus": [{"bankId": r["bank_id"], "status": r["status"], "count": r["n"]} for r in by_bank_status],
            "byIssueType": [{"issueType": r["issue_type"], "count": r["n"]} for r in by_issue_type],
            "totalComments": total_comments,
            "totalCorrections": total_corrections,
            "perUser": [
                {
                    "id": r["id"], "username": r["username"],
                    "reportsFiled": r["reports_filed"], "commentsPosted": r["comments_posted"],
                    "correctionsAuthored": r["corrections_authored"],
                }
                for r in per_user
            ],
            "recentActivity": recent_activity,
        }
    finally:
        conn.close()


# ============================================================
# Admin — role assignment. Owner-only: the one capability that isn't
# rank-additive from admin, since it lets the caller change who else
# holds which rank.
# ============================================================

VALID_ROLES = ("learner", "moderator", "reviewer", "editor", "admin", "owner")


class RoleAssignIn(BaseModel):
    role: str


@app.post("/api/admin/users/{user_id}/role")
def admin_assign_role(user_id: int, body: RoleAssignIn, actor: dict = Depends(require_cap("user.role.assign"))):
    if body.role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {VALID_ROLES}")
    conn = get_conn()
    try:
        cur = dict_cursor(conn)
        cur.execute("SELECT id, username, role FROM users WHERE id = %s", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        cur2 = conn.cursor()
        cur2.execute("UPDATE users SET role = %s WHERE id = %s", (body.role, user_id))
        cur2.execute(
            "INSERT INTO question_audit_log (bank_id, question_id, action, actor_id, before, after, note) "
            "VALUES (%s, %s, 'role_assigned', %s, %s, %s, %s)",
            ("_admin", f"user:{target['username']}", actor["id"],
             _json.dumps({"role": target["role"]}), _json.dumps({"role": body.role}),
             f"{actor['username']} set {target['username']}'s role to {body.role}"),
        )
        conn.commit()
        return {"status": "ok", "userId": user_id, "role": body.role}
    finally:
        conn.close()
