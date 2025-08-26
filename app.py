import os
import time
import json
import logging
from flask import Flask, request, jsonify
from pyairtable import Table
from dateutil import parser as dateparser
import google.generativeai as genai

# ------------------------
# Environment & Config
# ------------------------
AIRTABLE_API_KEY = os.getenv("AIRTABLE_API_KEY")
AIRTABLE_BASE_ID = os.getenv("AIRTABLE_BASE_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

if not AIRTABLE_API_KEY or not AIRTABLE_BASE_ID:
    raise RuntimeError("Missing AIRTABLE_API_KEY or AIRTABLE_BASE_ID")

if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)

APPLICANTS_TABLE = "Applicants"
PERSONAL_TABLE = "Personal Details"
WORK_TABLE = "Work Experience"
SALARY_TABLE = "Salary Preferences"
SHORTLIST_TABLE = "Shortlisted Leads"

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("airtable-service")

app = Flask(__name__)


# ------------------------
# Helpers
# ------------------------
def tbl(name):
    return Table(AIRTABLE_API_KEY, AIRTABLE_BASE_ID, name)


def years_between(start, end):
    try:
        s = dateparser.parse(start)
        e = dateparser.parse(end) if end else dateparser.parse("today")
        return (e - s).days / 365.25
    except Exception:
        return 0


def parse_output(text):
    out = {"Summary": "", "Score": None, "Issues": "", "Follow-Ups": ""}
    for line in text.splitlines():
        if line.startswith("Summary:"):
            out["Summary"] = line.split(":", 1)[1].strip()
        elif line.startswith("Score:"):
            try:
                out["Score"] = int(line.split(":", 1)[1].strip())
            except:
                pass
        elif line.startswith("Issues:"):
            out["Issues"] = line.split(":", 1)[1].strip()
        elif line.startswith("Follow-Ups:"):
            out["Follow-Ups"] = line.split(":", 1)[1].strip()
    return out


# ------------------------
# Core Functions
# ------------------------
def compress_applicant(applicant_id):
    applicants = tbl(APPLICANTS_TABLE)
    personal = tbl(PERSONAL_TABLE).all(
        formula=f"{{Applicant ID}} = '{applicant_id}'")
    work = tbl(WORK_TABLE).all(formula=f"{{Applicant ID}} = '{applicant_id}'")
    salary = tbl(SALARY_TABLE).all(
        formula=f"{{Applicant ID}} = '{applicant_id}'")

    compressed = {
        "personal": personal[0]["fields"] if personal else {},
        "experience": [r["fields"] for r in work],
        "salary": salary[0]["fields"] if salary else {},
        "meta": {"compressed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ")},
    }

    applicants.update(
        applicant_id, {"Compressed JSON": json.dumps(compressed)})
    return compressed


def decompress_applicant(applicant_id):
    applicants = tbl(APPLICANTS_TABLE)
    rec = applicants.get(applicant_id)
    if not rec or "Compressed JSON" not in rec.get("fields", {}):
        raise ValueError("No compressed JSON found")

    compressed = json.loads(rec["fields"]["Compressed JSON"])

    # Personal
    personal = tbl(PERSONAL_TABLE)
    rows = personal.all(formula=f"{{Applicant ID}} = '{applicant_id}'")
    if rows:
        personal.update(rows[0]["id"], compressed.get("personal", {}))
    else:
        data = compressed.get("personal", {})
        data["Applicant ID"] = [applicant_id]
        personal.create(data)

    # Work experience (reset)
    work = tbl(WORK_TABLE)
    for r in work.all(formula=f"{{Applicant ID}} = '{applicant_id}'"):
        work.delete(r["id"])
    for e in compressed.get("experience", []):
        e["Applicant ID"] = [applicant_id]
        work.create(e)

    # Salary
    salary = tbl(SALARY_TABLE)
    rows = salary.all(formula=f"{{Applicant ID}} = '{applicant_id}'")
    if rows:
        salary.update(rows[0]["id"], compressed.get("salary", {}))
    else:
        s = compressed.get("salary", {})
        s["Applicant ID"] = [applicant_id]
        salary.create(s)


def shortlist_applicant(applicant_id, compressed=None):
    applicants = tbl(APPLICANTS_TABLE)
    if not compressed:
        rec = applicants.get(applicant_id)
        compressed = json.loads(rec["fields"].get("Compressed JSON", "{}"))

    exp = compressed.get("experience", [])
    total_years = sum(
        [years_between(e.get("Start Date", ""), e.get("End Date", "")) for e in exp])
    tier1 = any(e.get("Company") in [
                "Google", "Meta", "OpenAI", "Microsoft", "Amazon"] for e in exp)

    salary = compressed.get("salary", {})
    rate = float(salary.get("Preferred Rate", 9999))
    avail = float(salary.get("Availability (hrs/wk)", 0))
    loc = (compressed.get("personal", {}).get("Location", "") or "").strip()
    allowed = {"US", "United States", "Canada",
               "UK", "United Kingdom", "Germany", "India"}

    meets = ((total_years >= 4)
             or tier1) and rate <= 100 and avail >= 20 and loc in allowed

    if meets:
        tbl(SHORTLIST_TABLE).create({
            "Applicant": [applicant_id],
            "Compressed JSON": json.dumps(compressed),
            "Score Reason": f"Exp: {total_years:.1f}yrs; Tier1:{tier1}; Rate:{rate}; Avail:{avail}; Loc:{loc}",
        })
        applicants.update(applicant_id, {"Shortlist Status": "Shortlisted"})
        return True
    else:
        applicants.update(applicant_id, {"Shortlist Status": "Rejected"})
        return False


def evaluate_applicant(applicant_id):
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY not set")

    applicants = tbl(APPLICANTS_TABLE)
    rec = applicants.get(applicant_id)
    compressed = json.loads(rec["fields"].get("Compressed JSON", "{}"))

    prompt = f"""
    You are a recruiting analyst. Given this JSON profile:
    {json.dumps(compressed, indent=2)}

    Return exactly:
    Summary: <text>
    Score: <integer>
    Issues: <list or None>
    Follow-Ups: <bullet list>
    """

    model = genai.GenerativeModel("gemini-1.5-flash")
    resp = model.generate_content(prompt)
    content = resp.text

    parsed = parse_output(content)

    applicants.update(applicant_id, {
        "LLM Summary": parsed["Summary"],
        "LLM Score": parsed["Score"],
        "LLM Follow-Ups": parsed["Follow-Ups"],
    })
    return parsed


# ------------------------
# Routes
# ------------------------
@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/compress", methods=["POST"])
def http_compress():
    body = request.get_json() or {}
    app_id = body.get("applicant_id")
    if not app_id:
        return jsonify({"error": "applicant_id required"}), 400
    try:
        compressed = compress_applicant(app_id)
        return jsonify({"ok": True, "compressed": compressed})
    except Exception as e:
        log.exception("compress error")
        return jsonify({"error": str(e)}), 500


@app.route("/decompress", methods=["POST"])
def http_decompress():
    body = request.get_json() or {}
    app_id = body.get("applicant_id")
    if not app_id:
        return jsonify({"error": "applicant_id required"}), 400
    try:
        decompress_applicant(app_id)
        return jsonify({"ok": True})
    except Exception as e:
        log.exception("decompress error")
        return jsonify({"error": str(e)}), 500


@app.route("/shortlist", methods=["POST"])
def http_shortlist():
    body = request.get_json() or {}
    app_id = body.get("applicant_id")
    if not app_id:
        return jsonify({"error": "applicant_id required"}), 400
    try:
        result = shortlist_applicant(app_id)
        return jsonify({"ok": True, "shortlisted": result})
    except Exception as e:
        log.exception("shortlist error")
        return jsonify({"error": str(e)}), 500


@app.route("/evaluate", methods=["POST"])
def http_evaluate():
    body = request.get_json() or {}
    app_id = body.get("applicant_id")
    if not app_id:
        return jsonify({"error": "applicant_id required"}), 400
    try:
        parsed = evaluate_applicant(app_id)
        return jsonify({"ok": True, "llm": parsed})
    except Exception as e:
        log.exception("evaluate error")
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
