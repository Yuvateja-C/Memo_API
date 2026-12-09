import json
import logging
import math
import os
import re
import time
from datetime import datetime
from typing import Iterator, Literal, Optional

import pandas as pd
from dotenv import load_dotenv
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from groq import Groq
from pydantic import BaseModel, Field

load_dotenv()  # must run before os.getenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("creditsentinel")

# =============================================================================
# CONFIG
# =============================================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, "memo_generation.log")

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
# Best production model available on standard (developer-plan) Groq keys.
# It is a *reasoning* model: hidden reasoning tokens count against max_tokens, so
# budgets below are generous and reasoning_effort is kept low for speed.
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
IS_REASONING_MODEL = "gpt-oss" in GROQ_MODEL
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]

MEMO_MAX_TOKENS = 1500   # includes hidden reasoning tokens
CHAT_MAX_TOKENS = 3000
CHAT_MAX_HISTORY = 10

# Risk model (single source of truth - used by the API, stats and chat)
CIBIL_MIN, CIBIL_RANGE = 300, 600
CIBIL_WEIGHT, FOIR_WEIGHT, SCORE_SCALE = 0.55, 0.45, 0.72
LOW_THRESHOLD, MEDIUM_THRESHOLD = 0.70, 0.50

DECISIONS = {"LOW": "APPROVE", "MEDIUM": "APPROVE WITH CONDITIONS", "HIGH": "REJECT"}

if GROQ_API_KEY:
    client: Optional[Groq] = Groq(api_key=GROQ_API_KEY)
else:
    client = None
    log.warning("GROQ_API_KEY not set - running in local fallback mode (no LLM calls).")

# =============================================================================
# APP
# =============================================================================

app = FastAPI(
    title="Loan Underwriting Memo API",
    description=(
        "AI-powered underwriting memo generation for Indian NBFC loan applications. "
        "Uses CIBIL scores, FOIR analysis and LLaMA via Groq to produce structured "
        "credit assessments."
    ),
    version="1.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,  # "*" origins + credentials is invalid per the CORS spec
    allow_methods=["*"],
    allow_headers=["*"],
)

# =============================================================================
# HELPERS
# =============================================================================


def norm_id(value) -> str:
    return str(value).strip().upper()


def clean(value):
    """Convert numpy / NaN / Timestamp values to JSON-safe native Python."""
    if value is None:
        return None
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):  # numpy scalar -> python scalar
        return value.item()
    return value


def row_to_dict(row: pd.Series) -> dict:
    return {k: clean(v) for k, v in row.items()}


def to_int(value, default=None):
    try:
        if value is None or (isinstance(value, float) and math.isnan(value)):
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def to_float(value, default=None):
    try:
        f = float(value)
        return default if math.isnan(f) else f
    except (TypeError, ValueError):
        return default


def money(value) -> str:
    f = to_float(value)
    return f"₹{f:,.0f}" if f is not None else "N/A"


def json_error(message: str, status: int) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": message})


# =============================================================================
# LOAD DATA
# =============================================================================

loan_apps = pd.read_csv(os.path.join(BASE_DIR, "loan_applications.csv"))
bureau = pd.read_csv(os.path.join(BASE_DIR, "bureau_data.csv"))
repayment = pd.read_csv(os.path.join(BASE_DIR, "repayment_history.csv"))

for _df in (loan_apps, bureau, repayment):
    _df["application_id"] = _df["application_id"].astype(str).str.strip()

features = loan_apps.merge(
    bureau.drop_duplicates("application_id"), on="application_id", how="left"
).drop_duplicates("application_id")

# =============================================================================
# RISK MODEL
# =============================================================================


def compute_risk_score(cibil, foir):
    """Works on scalars and on pandas Series."""
    cibil_component = (cibil - CIBIL_MIN) / CIBIL_RANGE
    foir_component = (100 - foir) / 100
    return (cibil_component * CIBIL_WEIGHT + foir_component * FOIR_WEIGHT) * SCORE_SCALE


def risk_level_for(score: float) -> str:
    if score >= LOW_THRESHOLD:
        return "LOW"
    if score >= MEDIUM_THRESHOLD:
        return "MEDIUM"
    return "HIGH"


def classify_cibil(cibil: float) -> str:
    if cibil >= 750:
        return "Excellent"
    if cibil >= 700:
        return "Good"
    if cibil >= 650:
        return "Fair"
    if cibil >= 550:
        return "Poor"
    return "Very Poor"


def classify_foir(foir: float) -> str:
    if foir < 30:
        return "Low"
    if foir < 50:
        return "Moderate"
    return "High"


# Missing bureau data is treated as worst-case (CIBIL 300, FOIR 100)
features["risk_score"] = compute_risk_score(
    features["cibil_score"].fillna(CIBIL_MIN), features["foir"].fillna(100)
)
features["risk_level"] = "HIGH"
features.loc[features["risk_score"] >= MEDIUM_THRESHOLD, "risk_level"] = "MEDIUM"
features.loc[features["risk_score"] >= LOW_THRESHOLD, "risk_level"] = "LOW"
features["decision"] = features["risk_level"].map(DECISIONS)

# Fast O(1) lookups by (upper-cased) application id
features_idx = features.set_index(features["application_id"].str.upper())
features_idx.index.name = None
repayment_idx = repayment.drop_duplicates("application_id").set_index(
    repayment["application_id"].drop_duplicates().str.upper()
)
repayment_idx.index.name = None


def find_application(app_id: str) -> Optional[pd.Series]:
    key = norm_id(app_id)
    return features_idx.loc[key] if key in features_idx.index else None


def find_repayment(app_id: str) -> dict:
    key = norm_id(app_id)
    if key not in repayment_idx.index:
        return {}
    r = repayment_idx.loc[key]
    return {
        "is_default": to_int(r.get("is_default")),
        # NaN for non-defaulters -> None (int(NaN) used to crash the whole memo)
        "first_default_month": to_int(r.get("first_default_month")),
        "max_days_past_due": to_int(r.get("max_days_past_due")),
        "total_payments_made": to_int(r.get("total_payments_made")),
        "default_probability_actual": to_float(r.get("default_probability_actual")),
    }


def analyze(row: pd.Series) -> dict:
    cibil = to_int(row.get("cibil_score"), CIBIL_MIN)
    foir = to_float(row.get("foir"), 100.0)
    score = float(compute_risk_score(cibil, foir))
    level = risk_level_for(score)
    return {
        "cibil": cibil,
        "foir": foir,
        "cibil_category": classify_cibil(cibil),
        "foir_category": classify_foir(foir),
        "risk_score": score,
        "risk_level": level,
        "decision": DECISIONS[level],
    }


# =============================================================================
# GLOBAL STATS
# =============================================================================

stats_total_apps = int(len(features))
stats_avg_cibil = float(features["cibil_score"].mean())
stats_avg_foir = float(features["foir"].mean())
stats_approval_rate = float((features["decision"] == "APPROVE").mean() * 100)
stats_total_debt = float(features["total_outstanding_debt"].fillna(0).sum())

decision_counts = {k: int(v) for k, v in features["decision"].value_counts().items()}
risk_counts = {k: int(v) for k, v in features["risk_level"].value_counts().items()}
purpose_counts = {k: int(v) for k, v in features["loan_purpose"].value_counts().items()}

scatter_sample = (
    features[["monthly_income", "requested_loan_amount", "risk_level"]]
    .sample(min(500, len(features)), random_state=42)
    .fillna(0)
    .to_dict(orient="records")
)

# =============================================================================
# MEMO GENERATION
# =============================================================================

Template = Literal["executive", "detailed", "compliance"]

FALLBACK_REASONS = {
    "LOW": [
        "Strong CIBIL score indicates consistent credit repayment history and financial discipline.",
        "Low FOIR suggests comfortable debt servicing capability with minimal leverage risk.",
        "Stable employment profile provides steady cash flows to support monthly obligations.",
    ],
    "MEDIUM": [
        "Satisfactory CIBIL score although showing minor utilization peaks in recent cycles.",
        "Moderate FOIR indicates acceptable capacity but requires monitoring of total debt limits.",
        "Employment tenure is stable, supporting a conditional approval framework.",
    ],
    "HIGH": [
        "Low CIBIL score indicating elevated credit risk and possible late repayments or write-offs.",
        "High FOIR leaving inadequate disposable income for buffer servicing.",
        "Employment history shows shorter tenure, indicating potential income instability.",
    ],
}

REASON_RE = re.compile(r"REASON\s*([1-3])\s*[:\-–.)]\s*(.+)", re.IGNORECASE)


def build_memo_prompt(row: pd.Series, a: dict) -> str:
    return f"""You are a senior NBFC underwriting analyst.

Applicant Profile:
Risk Level: {a['risk_level']}
Risk Score: {a['risk_score']:.4f}
CIBIL Score: {a['cibil']}
CIBIL Category: {a['cibil_category']}
FOIR: {a['foir']}
FOIR Category: {a['foir_category']}
Employment Years: {row.get('employment_years')}
Monthly Income: {row.get('monthly_income')}
Loan Amount: {row.get('requested_loan_amount')}

RULES:
CIBIL: Excellent = 750+, Good = 700-749, Fair = 650-699, Poor = 550-649, Very Poor = Below 550
FOIR: Low = Below 30, Moderate = 30-49, High = 50+

Never contradict the supplied categories.
Never describe a low FOIR as risky.
Never describe a CIBIL below 550 as good.

Generate exactly three lines, nothing else:
REASON 1: Credit profile assessment.
REASON 2: Repayment capacity assessment.
REASON 3: Employment and stability assessment.

Keep each reason under 25 words."""


def reasoning_params(effort: str) -> dict:
    """Extra request params for gpt-oss reasoning models (sent via extra_body so it
    works on any groq SDK version)."""
    return {"extra_body": {"reasoning_effort": effort}} if IS_REASONING_MODEL else {}


def generate_memo_text(prompt: str, risk_level: str) -> tuple[str, float, bool]:
    """Returns (memo_text, elapsed_seconds, used_fallback)."""
    start = time.time()
    try:
        if client is None:
            raise RuntimeError("GROQ_API_KEY not configured")
        resp = client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=MEMO_MAX_TOKENS,
            temperature=0.1,
            **reasoning_params("low"),
        )
        content = (resp.choices[0].message.content or "").strip()
        if not content:
            raise RuntimeError("model returned empty content")
        return content, time.time() - start, False
    except Exception as err:
        log.warning("Groq memo generation failed (%s) - using rule-based fallback", err)
        memo = "\n".join(f"REASON {i}: {t}" for i, t in enumerate(FALLBACK_REASONS[risk_level], 1))
        return memo, time.time() - start, True


def parse_reasons(text: str, risk_level: str) -> list[str]:
    """Robust parser: tolerates **bold**, '-', '.' separators and missing lines."""
    found: dict[int, str] = {}
    for line in (text or "").splitlines():
        m = REASON_RE.search(line.replace("*", ""))
        if m:
            found.setdefault(int(m.group(1)), m.group(2).strip())
    defaults = FALLBACK_REASONS[risk_level]
    return [found.get(i) or defaults[i - 1] for i in (1, 2, 3)]


def correct_reasons(reasons: list[str], cibil: int, foir: float) -> tuple[list[str], bool]:
    """Guardrail: overwrite LLM statements that contradict the hard numbers."""
    reasons = list(reasons)
    corrected = False
    text = " ".join(reasons).lower()

    if foir < 30 and any(p in text for p in ("high foir", "foir is high", "foir of high")):
        reasons[1] = (
            f"FOIR of {foir:.2f} indicates manageable existing obligations "
            f"and healthy repayment capacity."
        )
        corrected = True

    if cibil < 550 and any(p in text for p in ("good credit", "strong credit", "above average", "excellent credit")):
        reasons[0] = (
            f"CIBIL score of {cibil} indicates elevated credit risk "
            f"requiring cautious underwriting review."
        )
        corrected = True

    return reasons, corrected


def log_memo_entry(entry: dict) -> None:
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as err:  # read-only disks (e.g. some hosts) must not break requests
        log.warning("Logging failed (non-fatal): %s", err)


class MemoRequest(BaseModel):
    application_id: str
    template: Template = "executive"


@app.get("/")
def home():
    return {"message": "API Working"}


@app.get("/health")
def health():
    return {"status": "ok", "llm_enabled": client is not None, "model": GROQ_MODEL}


# NOTE: plain `def` (not `async def`): the body does blocking I/O (pandas, Groq), and
# FastAPI runs sync endpoints in a threadpool instead of freezing the event loop.
@app.post("/api/memo")
def generate_memo(req: MemoRequest, template: Optional[Template] = None):
    start_time = time.time()
    template = template or req.template  # query param (old behaviour) or body field

    try:
        row = find_application(req.application_id)
        if row is None:
            msg = f"Application ID '{req.application_id}' not found"
            log_memo_entry({
                "timestamp": datetime.now().isoformat(),
                "application_id": req.application_id,
                "latency_ms": round((time.time() - start_time) * 1000, 2),
                "status": "error",
                "error": msg,
            })
            return json_error(msg, 404)

        app_id = str(row["application_id"])
        a = analyze(row)
        repayment_info = find_repayment(app_id)
        cibil, foir = a["cibil"], a["foir"]
        risk_level, risk_score, decision = a["risk_level"], a["risk_score"], a["decision"]

        # ---- custom insights ----
        years = to_float(row.get("employment_years"), 0.0)
        income_stability = "Stable" if years >= 3 else "Fluctuating" if years >= 1 else "Declining"

        if to_int(row.get("has_previous_default"), 0) == 1:
            repayment_pattern = "Frequent Default"
        elif cibil >= 700:
            repayment_pattern = "On-time"
        else:
            repayment_pattern = "Occasional Late"

        inquiries = to_int(row.get("num_credit_inquiries_90d"), 0)
        inquiry_trend = "Low" if inquiries <= 2 else "Moderate" if inquiries <= 5 else "High"

        confidence = {"LOW": "High", "MEDIUM": "Medium", "HIGH": "Low"}[risk_level]
        confidence_reasoning = (
            f"Confidence is {confidence} based on CIBIL score of {cibil}, "
            f"FOIR of {foir}, and overall risk classification of {risk_level}."
        )

        # ---- LLM reasons + guardrails ----
        memo_text, elapsed, used_fallback = generate_memo_text(build_memo_prompt(row, a), risk_level)
        reasons = parse_reasons(memo_text, risk_level)
        reasons, hallucination_corrected = correct_reasons(reasons, cibil, foir)

        # ---- memo sections ----
        profile = (
            f"Applicant {row.get('applicant_name')} applied for a loan of "
            f"{money(row.get('requested_loan_amount'))}. "
            f"Monthly income is {money(row.get('monthly_income'))}. "
            f"Employment history shows {row.get('employment_years')} years of work experience."
        )
        risk_assessment = (
            f"Overall application risk is classified as {risk_level}. "
            f"The evaluated risk score is {risk_score:.4f}."
        )
        credit_history = (
            f"Applicant has a CIBIL score of {cibil} which falls under the "
            f"{a['cibil_category']} credit category. "
            f"Credit behavior analysis was included in underwriting evaluation."
        )
        repayment_capacity = (
            f"FOIR recorded is {foir:.2f}, categorized as {a['foir_category']}. "
            f"Income and obligation levels were evaluated to determine repayment capacity."
        )
        risk_factors = f"1. {reasons[0]} 2. {reasons[1]} 3. {reasons[2]}"
        recommendation = f"Final underwriting recommendation: {decision}"

        latency_ms = round((time.time() - start_time) * 1000, 2)
        log_memo_entry({
            "timestamp": datetime.now().isoformat(),
            "application_id": app_id,
            "latency_ms": latency_ms,
            "sections_present": 6,
            "hallucination_detected": hallucination_corrected,
            "llm_fallback_used": used_fallback,
            "risk_level": risk_level,
            "decision": decision,
            "status": "success",
        })

        base = {
            "template": template,
            "application_id": app_id,
            "applicant_name": str(row.get("applicant_name")),
            "risk_level": risk_level,
            "risk_score": round(risk_score, 4),
            "decision": decision,
        }
        timing = {"generation_time_seconds": round(elapsed, 3)}

        if template == "executive":
            return {
                **base,
                "risk_factors": risk_factors,
                "recommendation": recommendation,
                "confidence": confidence,
                **timing,
                "latency_ms": latency_ms,
            }

        if template == "detailed":
            return {
                **base,
                "risk_tier": risk_level,
                "profile": profile,
                "risk_assessment": risk_assessment,
                "credit_history": credit_history,
                "repayment_history": repayment_info,
                "repayment_capacity": repayment_capacity,
                "risk_factors": risk_factors,
                "recommendation": recommendation,
                "custom_insights": {
                    "income_stability": income_stability,
                    "repayment_pattern": repayment_pattern,
                    "inquiry_trend": inquiry_trend,
                    "recommendation_confidence": confidence,
                    "confidence_reasoning": confidence_reasoning,
                },
                **timing,
                "latency_ms": latency_ms,
            }

        # compliance
        has_default = to_int(row.get("has_previous_default"), 0)
        return {
            **base,
            "credit_bureau_information": {
                "cibil_score": cibil,
                "credit_inquiries_90d": inquiries,
                "has_previous_default": has_default,
            },
            "regulatory_checks": {
                "foir": foir,
                "has_previous_default": has_default,
                "repayment_history": repayment_info,
            },
            "consent_tracking": {"source": "Loan Application", "application_id": app_id},
            "audit_trail": {
                "timestamp": datetime.now().isoformat(),
                "risk_score": round(risk_score, 4),
                "risk_level": risk_level,
                "latency_ms": latency_ms,
            },
            **timing,
        }

    except Exception as e:
        log.exception("Memo generation failed")
        log_memo_entry({
            "timestamp": datetime.now().isoformat(),
            "application_id": req.application_id,
            "latency_ms": round((time.time() - start_time) * 1000, 2),
            "status": "error",
            "error": str(e),
        })
        return json_error(str(e), 500)


# =============================================================================
# DASHBOARD APIS
# =============================================================================


@app.get("/api/stats")
def get_stats():
    return {
        "total_applications": stats_total_apps,
        "average_cibil": round(stats_avg_cibil, 2),
        "average_foir": round(stats_avg_foir, 2),
        "approval_rate": round(stats_approval_rate, 2),
        "total_outstanding_debt": stats_total_debt,
        "decisions": decision_counts,
        "risk_levels": risk_counts,
        "purposes": purpose_counts,
        "scatter_data": scatter_sample,
    }


@app.get("/api/applications")
def list_applications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    search: str = "",
    risk_level: str = "",
    decision: str = "",
    sort_by: str = "",
    sort_order: str = "asc",
):
    df = features

    if search.strip():
        s = search.strip()
        df = df[
            df["application_id"].str.contains(s, case=False, na=False, regex=False)
            | df["applicant_name"].astype(str).str.contains(s, case=False, na=False, regex=False)
        ]
    if risk_level.strip():
        df = df[df["risk_level"].str.upper() == risk_level.strip().upper()]
    if decision.strip():
        df = df[df["decision"].str.upper() == decision.strip().upper()]
    if sort_by in df.columns:
        df = df.sort_values(by=sort_by, ascending=(sort_order.lower() != "desc"))

    start = (page - 1) * page_size
    subset = df.iloc[start:start + page_size]

    return {
        "total": int(len(df)),
        "page": page,
        "page_size": page_size,
        "applications": [row_to_dict(r) for _, r in subset.iterrows()],
    }


@app.get("/api/applications/{application_id}")
def get_application_details(application_id: str):
    row = find_application(application_id)
    if row is None:
        # (the old `return {...}, 404` returned a JSON *array* with HTTP 200)
        return json_error(f"Application {application_id} not found", 404)

    details = row_to_dict(row)
    details["repayment_history"] = find_repayment(str(row["application_id"]))
    return details


# =============================================================================
# CHAT (SSE streaming)
# =============================================================================

OPEN_TAG, CLOSE_TAG = "<thought>", "</thought>"
APP_ID_RE = re.compile(r"\bAPP-\d+\b", re.IGNORECASE)
THOUGHT_BLOCK_RE = re.compile(r"<thought>.*?</thought>", re.DOTALL)


class ChatRequestModel(BaseModel):
    message: str
    history: list[dict] = Field(default_factory=list)


def sse(kind: str, content: str) -> str:
    return f"data: {json.dumps({'type': kind, 'content': content})}\n\n"


class ThoughtSplitter:
    """
    Incrementally splits a token stream into THOUGHT and FINAL_RESPONSE parts.

    Handles what the old parser got wrong:
      * model skipped <thought> entirely  -> everything is the final answer
      * tags split across chunks ("<tho" + "ught>") -> never leak into the UI
      * model never closed </thought>     -> thought text is promoted to the answer
    """

    def __init__(self):
        self.buf = ""
        self.state = "start"  # start -> thought -> final
        self.final_sent = False
        self.thought_text = ""

    @staticmethod
    def _partial_suffix(buf: str, tag: str) -> int:
        for k in range(min(len(tag) - 1, len(buf)), 0, -1):
            if buf.endswith(tag[:k]):
                return k
        return 0

    def feed(self, text: str) -> list[tuple[str, str]]:
        self.buf += text
        out: list[tuple[str, str]] = []
        while True:
            if self.state == "start":
                stripped = self.buf.lstrip()
                if not stripped:
                    break
                if stripped.startswith(OPEN_TAG):
                    self.buf, self.state = stripped[len(OPEN_TAG):], "thought"
                    continue
                if OPEN_TAG.startswith(stripped):  # still might become "<thought>"
                    break
                self.state = "final"
                continue

            if self.state == "thought":
                i = self.buf.find(CLOSE_TAG)
                if i != -1:
                    if self.buf[:i]:
                        out.append(("THOUGHT", self.buf[:i]))
                        self.thought_text += self.buf[:i]
                    self.buf = self.buf[i + len(CLOSE_TAG):].lstrip("\n")
                    self.state = "final"
                    continue
                keep = self._partial_suffix(self.buf, CLOSE_TAG)
                emit = self.buf[: len(self.buf) - keep]
                if emit:
                    out.append(("THOUGHT", emit))
                    self.thought_text += emit
                self.buf = self.buf[len(self.buf) - keep:]
                break

            if self.buf:  # final
                out.append(("FINAL_RESPONSE", self.buf))
                self.final_sent = True
                self.buf = ""
            break
        return out

    def finish(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if self.state == "thought":
            self.thought_text += self.buf
            if not self.final_sent and self.thought_text.strip():
                out.append(("FINAL_RESPONSE", self.thought_text.strip()))
                self.final_sent = True
        elif self.buf.strip():
            out.append(("FINAL_RESPONSE", self.buf))
            self.final_sent = True
        self.buf = ""
        return out


def build_system_prompt() -> str:
    if IS_REASONING_MODEL:  # native reasoning is streamed separately - no tags needed
        output_format = (
            "OUTPUT FORMAT: answer in clean Markdown (no raw HTML or JSON) and end with "
            "2-3 short follow-up questions the user could ask."
        )
    else:
        output_format = (
            "OUTPUT FORMAT (follow exactly):\n"
            "1. First write brief reasoning inside <thought>...</thought>.\n"
            "2. Immediately after </thought>, write the final answer in clean Markdown (no raw HTML or JSON).\n"
            "3. End with 2-3 short follow-up questions the user could ask."
        )
    return f"""You are the CreditSentinel Loan Underwriting Assistant, a helpful AI assistant for NBFC credit officers.
Global statistics for all {stats_total_apps:,} applications:
- Overall Approval Rate: {stats_approval_rate:.2f}%
- Average CIBIL Score: {stats_avg_cibil:.2f}
- Average FOIR: {stats_avg_foir:.2f}%
- Total Outstanding Debt: ₹{stats_total_debt:,.2f}
- Risk Levels: Low ({risk_counts.get('LOW', 0)}), Medium ({risk_counts.get('MEDIUM', 0)}), High ({risk_counts.get('HIGH', 0)})
- Decisions: Approved ({decision_counts.get('APPROVE', 0)}), Approved with Conditions ({decision_counts.get('APPROVE WITH CONDITIONS', 0)}), Rejected ({decision_counts.get('REJECT', 0)})

Risk scoring rules:
- risk_score = (cibil_component * {CIBIL_WEIGHT} + foir_component * {FOIR_WEIGHT}) * {SCORE_SCALE}
- cibil_component = (CIBIL - 300) / 600 ; foir_component = (100 - FOIR) / 100
- score >= {LOW_THRESHOLD:.2f} LOW risk (APPROVE); {MEDIUM_THRESHOLD:.2f} to {LOW_THRESHOLD:.2f} MEDIUM (APPROVE WITH CONDITIONS); below {MEDIUM_THRESHOLD:.2f} HIGH (REJECT)

Only use the statistics and application context provided. If an application is reported as not found, say so - never invent applicant data.

{output_format}"""


def build_app_context(app_id: str) -> str:
    row = find_application(app_id)
    if row is None:
        return f"Application {app_id} was NOT FOUND in the database."
    rep = find_repayment(app_id)
    rep_line = (
        f"Repayment History: Defaults={rep.get('is_default')}, Max DPD={rep.get('max_days_past_due')}, "
        f"Default Probability={rep.get('default_probability_actual')}"
        if rep else "Repayment History: not available"
    )
    return (
        f"Context for Application {app_id}:\n"
        f"Applicant Name: {row.get('applicant_name')}\n"
        f"CIBIL Score: {clean(row.get('cibil_score'))}\n"
        f"FOIR: {clean(row.get('foir'))}\n"
        f"Requested Loan: {money(row.get('requested_loan_amount'))} for {clean(row.get('requested_tenure_months'))} months\n"
        f"Monthly Income: {money(row.get('monthly_income'))}\n"
        f"Education: {clean(row.get('education'))}\n"
        f"City: {clean(row.get('city'))} (Tier {clean(row.get('city_tier'))})\n"
        f"Employment: {clean(row.get('employment_type'))} for {clean(row.get('employment_years'))} years\n"
        f"Risk Score: {to_float(row.get('risk_score'), 0):.4f}\n"
        f"Risk Level: {row.get('risk_level')}\n"
        f"Decision: {row.get('decision')}\n"
        f"{rep_line}"
    )


def history_to_messages(history: list[dict]) -> list[dict]:
    """Accepts {role, content} or Gemini-style {role, parts:[{text}]} history."""
    messages = []
    for m in history[-CHAT_MAX_HISTORY:]:
        if not isinstance(m, dict):
            continue
        role = "assistant" if str(m.get("role", "user")).lower() in ("model", "assistant", "bot", "ai") else "user"

        content = m.get("content")
        if content is None and isinstance(m.get("parts"), list):
            content = " ".join(
                str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in m["parts"]
            )
        if content is None:
            content = m.get("text") or m.get("message")

        content = str(content or "")
        if role == "assistant":
            content = THOUGHT_BLOCK_RE.sub("", content)
        content = content.strip()
        if content:
            messages.append({"role": role, "content": content})
    return messages


def suggestions_for(app_id: Optional[str]) -> list[str]:
    if app_id:
        return [f"Show repayment history for {app_id}", f"Is {app_id} high risk?", "Back to statistics summary"]
    return ["What is the average CIBIL score?", "Explain rejection details for APP-000004", "What is the overall approval rate?"]


def local_answer(query: str, app_id: Optional[str]) -> str:
    """Rule-based answer used when the LLM is unavailable."""
    q = query.lower()

    if app_id:
        row = find_application(app_id)
        if row is None:
            return f"Application ID **{app_id}** was not found. Please verify the format (e.g. APP-000001)."
        rep = find_repayment(app_id)
        prob = to_float(rep.get("default_probability_actual"))
        rep_str = (
            f"Defaults={rep.get('is_default')}, Max DPD={rep.get('max_days_past_due')}, "
            f"Probability={round(prob * 100, 1) if prob is not None else 'N/A'}%"
            if rep else "None on record"
        )
        return (
            f"### Application Details for **{row.get('applicant_name')}** ({app_id})\n\n"
            f"- **Decision:** `{row.get('decision')}` ({row.get('risk_level')} risk)\n"
            f"- **CIBIL Score:** `{clean(row.get('cibil_score'))}`\n"
            f"- **FOIR:** `{to_float(row.get('foir'), 0):.1f}%`\n"
            f"- **Monthly Income:** {money(row.get('monthly_income'))}\n"
            f"- **Requested Loan:** {money(row.get('requested_loan_amount'))} for {clean(row.get('requested_tenure_months'))} months\n"
            f"- **Employment:** {clean(row.get('employment_type'))} ({clean(row.get('employment_years'))} years)\n"
            f"- **Repayment Record:** {rep_str}\n"
        )

    if any(w in q for w in ("average", "stat", "summary", "approval", "rate")):
        return (
            f"### Portfolio Statistics\n\n"
            f"Across **{stats_total_apps:,}** applications:\n"
            f"- **Average CIBIL Score:** `{stats_avg_cibil:.1f}`\n"
            f"- **Average FOIR:** `{stats_avg_foir:.1f}%`\n"
            f"- **Approval Rate:** `{stats_approval_rate:.2f}%`\n"
            f"- **Total Outstanding Debt:** ₹{stats_total_debt:,.2f}\n"
            f"- **Approved:** {decision_counts.get('APPROVE', 0):,} | "
            f"**Conditional:** {decision_counts.get('APPROVE WITH CONDITIONS', 0):,} | "
            f"**Rejected:** {decision_counts.get('REJECT', 0):,}\n"
        )

    return (
        f"### CreditSentinel Assistant (Local Mode)\n\n"
        f"The AI service is currently unavailable, so I'm answering from the local database of "
        f"**{stats_total_apps:,}** loans.\n\n"
        f"You can ask about:\n"
        f"1. A specific application (e.g. *Tell me about APP-000001*)\n"
        f"2. Portfolio statistics (e.g. *What is the average CIBIL score?*)\n"
    )


def chat_event_stream(user_query: str, messages: list[dict], app_id: Optional[str]) -> Iterator[str]:
    splitter = ThoughtSplitter()
    try:
        if client is None:
            raise RuntimeError("GROQ_API_KEY not configured")

        stream = client.chat.completions.create(
            model=GROQ_MODEL,
            messages=messages,
            max_tokens=CHAT_MAX_TOKENS,
            temperature=0.4,
            stream=True,
            **reasoning_params("medium"),
        )
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            # gpt-oss streams its native reasoning separately from the answer
            reasoning = getattr(delta, "reasoning", None)
            if reasoning:
                yield sse("THOUGHT", reasoning)
            text = delta.content
            if text:
                for kind, content in splitter.feed(text):
                    yield sse(kind, content)

        for kind, content in splitter.finish():
            yield sse(kind, content)

        if not splitter.final_sent:
            raise RuntimeError("model returned no answer")

    except Exception as err:
        log.exception("Chat generation failed: %s", err)
        if splitter.final_sent:
            yield sse("FINAL_RESPONSE", "\n\n_(Response interrupted - please try again.)_")
        else:
            yield sse("THOUGHT", "AI service unavailable - answering from the local database...")
            text = local_answer(user_query, app_id)
            words = text.split(" ")
            for i in range(0, len(words), 4):
                yield sse("FINAL_RESPONSE", " ".join(words[i:i + 4]) + " ")
                time.sleep(0.03)

    for s in suggestions_for(app_id):
        yield sse("SUGGESTION", s)
    yield "data: [DONE]\n\n"


@app.post("/api/chat")
def chat(request: ChatRequestModel):
    user_query = request.message.strip()

    match = APP_ID_RE.search(user_query)
    app_id = match.group(0).upper() if match else None

    current = user_query
    if app_id:
        current = f"{build_app_context(app_id)}\n\nUser Question: {user_query}"

    messages = [{"role": "system", "content": build_system_prompt()}]
    messages += history_to_messages(request.history)
    messages.append({"role": "user", "content": current})

    return StreamingResponse(
        chat_event_stream(user_query, messages, app_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )
