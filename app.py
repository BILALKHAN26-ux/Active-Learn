import gc
import io
import os
import json
import math
import base64
import random
import sqlite3
from flask import Flask, render_template, request, jsonify
from pypdf import PdfReader, PdfWriter
from dotenv import load_dotenv
from google import genai
from google.genai import types

try:
    from PIL import Image
except ImportError:
    Image = None

load_dotenv()

app = Flask(__name__)
client = genai.Client(
    api_key=os.getenv("GEMINI_API_KEY"),
    http_options=types.HttpOptions(api_version="v1beta")
)

DB_PATH = "edusphere.db"


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS saved_quizzes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_name TEXT NOT NULL,
                quiz_json TEXT NOT NULL,
                preview_image TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS doc_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_tag TEXT NOT NULL,
                chunk_text TEXT NOT NULL,
                embedding_json TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS quiz_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_name TEXT NOT NULL,
                answered INTEGER NOT NULL,
                correct INTEGER NOT NULL,
                total INTEGER NOT NULL,
                percentage INTEGER NOT NULL,
                preview_image TEXT,
                attempted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        for alter_sql in [
            "ALTER TABLE saved_quizzes ADD COLUMN preview_image TEXT",
            "ALTER TABLE quiz_attempts ADD COLUMN answered INTEGER DEFAULT 5",
            "ALTER TABLE quiz_attempts ADD COLUMN correct INTEGER DEFAULT 0",
            "ALTER TABLE quiz_attempts ADD COLUMN preview_image TEXT"
        ]:
            try:
                conn.execute(alter_sql)
            except sqlite3.OperationalError:
                pass
        try:
            conn.execute("UPDATE quiz_attempts SET correct = score WHERE correct = 0 AND score IS NOT NULL")
        except sqlite3.OperationalError:
            pass


init_db()


def save_quiz_to_db(doc_name, quiz_data, preview_image=None):
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "INSERT INTO saved_quizzes (doc_name, quiz_json, preview_image) VALUES (?, ?, ?)",
            (doc_name, json.dumps(quiz_data), preview_image)
        )
        return cursor.lastrowid


def get_quiz_from_db(quiz_id):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT doc_name, quiz_json, preview_image FROM saved_quizzes WHERE id = ?",
            (quiz_id,)
        ).fetchone()
    if not row:
        return None, [], None
    return row[0], json.loads(row[1]), row[2]


def get_recent_quizzes(limit=6):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, doc_name, preview_image, created_at FROM saved_quizzes ORDER BY id DESC LIMIT ?",
            (limit,)
        ).fetchall()
    return [
        {"id": r[0], "doc_name": r[1], "preview_image": r[2], "created_at": r[3]}
        for r in rows
    ]


def get_attempt_history(limit=10):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT doc_name,
                   COALESCE(answered, total),
                   COALESCE(correct, 0),
                   total,
                   percentage,
                   preview_image,
                   attempted_at
            FROM quiz_attempts
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,)
        ).fetchall()
    return [
        {
            "doc_name": r[0],
            "answered": r[1],
            "correct": r[2],
            "total": r[3],
            "percentage": r[4],
            "preview_image": r[5],
            "attempted_at": r[6]
        }
        for r in rows
    ]


def detect_image_mime(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None


def prepare_image_asset(raw_bytes):
    mime = detect_image_mime(raw_bytes)
    if not mime:
        return None, None

    if Image is not None:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                if img.width < 120 or img.height < 120:
                    return None, None
                if img.mode in ("RGBA", "LA", "P"):
                    bg = Image.new("RGB", img.size, (255, 255, 255))
                    rgba = img.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    img = bg
                elif img.mode != "RGB":
                    img = img.convert("RGB")
                img.thumbnail((640, 640))
                out = io.BytesIO()
                img.save(out, format="JPEG", quality=72, optimize=True)
                return out.getvalue(), "image/jpeg"
        except Exception:
            pass

    if len(raw_bytes) > 450000:
        return None, None
    return raw_bytes, mime


def extract_images_from_pdf(file_bytes, page_indices, max_images=2):
    reader = PdfReader(io.BytesIO(file_bytes))
    extracted = []
    seen_sizes = set()

    for idx in page_indices[:4]:
        if len(extracted) >= max_images:
            break
        page = reader.pages[idx]
        try:
            for img in getattr(page, "images", []):
                if len(extracted) >= max_images:
                    break
                raw_data = getattr(img, "data", b"")
                raw_size = len(raw_data)
                if raw_size < 6000 or raw_size in seen_sizes:
                    continue
                clean_bytes, clean_mime = prepare_image_asset(raw_data)
                if not clean_bytes:
                    continue
                seen_sizes.add(raw_size)
                b64 = base64.b64encode(clean_bytes).decode("ascii")
                extracted.append({
                    "id": f"img_{len(extracted)}",
                    "page": idx + 1,
                    "mime": clean_mime,
                    "bytes": clean_bytes,
                    "data_uri": f"data:{clean_mime};base64,{b64}"
                })
        except Exception:
            continue

    del reader
    gc.collect()
    return extracted


def extract_and_chunk(file_bytes, filename, chunk_size=1200, overlap=150):
    raw_text = ""
    sampled_indices = []

    if filename.endswith(".pdf"):
        reader = PdfReader(io.BytesIO(file_bytes))
        total_pages = len(reader.pages)
        sampled_indices = sorted(random.sample(range(total_pages), min(total_pages, 8)))
        for idx in sampled_indices:
            page_text = reader.pages[idx].extract_text()
            if page_text:
                raw_text += page_text + "\n"
        del reader
        gc.collect()
    elif filename.endswith(".txt"):
        raw_text = file_bytes.decode("utf-8", errors="ignore")

    raw_text = raw_text.strip()
    if not raw_text:
        return [], sampled_indices

    chunks = []
    step = chunk_size - overlap
    for i in range(0, len(raw_text), step):
        piece = raw_text[i:i + chunk_size].strip()
        if len(piece) > 30:
            chunks.append(piece)

    return chunks[:15], sampled_indices


def sample_scanned_pdf(file_bytes, max_pages=4):
    reader = PdfReader(io.BytesIO(file_bytes))
    total_pages = len(reader.pages)
    if total_pages == 0:
        return None, []

    page_indices = sorted(random.sample(range(total_pages), min(total_pages, max_pages)))
    writer = PdfWriter()
    for idx in page_indices:
        writer.add_page(reader.pages[idx])

    output_stream = io.BytesIO()
    writer.write(output_stream)
    del reader
    gc.collect()
    return output_stream.getvalue(), page_indices


def cosine_similarity(vec_a, vec_b):
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def retrieve_context_via_vectors(chunks, doc_tag):
    emb_result = client.models.embed_content(
        model="gemini-embedding-001",
        contents=chunks
    )
    embeddings = [e.values for e in emb_result.embeddings]

    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany(
            "INSERT INTO doc_chunks (doc_tag, chunk_text, embedding_json) VALUES (?, ?, ?)",
            [(doc_tag, chunk, json.dumps(emb)) for chunk, emb in zip(chunks, embeddings)]
        )

    query_emb = client.models.embed_content(
        model="gemini-embedding-001",
        contents="Core concepts, definitions, mechanisms, and key technical facts"
    ).embeddings[0].values

    scored = [
        (cosine_similarity(query_emb, emb), chunk)
        for chunk, emb in zip(chunks, embeddings)
    ]
    scored.sort(key=lambda item: item[0], reverse=True)
    top_chunks = [chunk for _, chunk in scored[:min(len(scored), 5)]]
    return "\n\n".join(top_chunks)


def shuffle_quiz_options(questions):
    for q in questions:
        options = q.get("options", [])
        if not options:
            continue
        safe_idx = max(0, min(int(q.get("correct_index", 0)), len(options) - 1))
        correct_text = options[safe_idx]
        random.shuffle(options)
        q["correct_index"] = options.index(correct_text)
    return questions


@app.route("/", methods=["GET"])
def index():
    return render_template(
        "index.html",
        saved_quizzes=get_recent_quizzes(),
        attempt_history=get_attempt_history()
    )


@app.route("/generate", methods=["POST"])
def generate():
    file = request.files.get("document") or request.files.get("file")
    if not file or file.filename == "":
        return jsonify({"error": "Please select a valid .pdf, .txt, .png, or .jpg file."}), 400

    filename = file.filename.lower()
    file_bytes = file.read()

    if not file_bytes:
        return jsonify({"error": "The uploaded file is empty."}), 400

    difficulty_rules = """
DIFFICULTY & COGNITIVE LEVEL (MODERATE TO DIFFICULT):
- Strictly forbid simple identification, definition, or direct label-reading questions (never ask "What is X?" or "Which part is labeled Y?").
- Every image-based question must require 2 to 3 steps of reasoning: tracing a process/signal/flow through the figure, predicting the outcome of a modified condition or fault ("what-if" scenario), comparing two stages in the diagram, or combining a visual detail from the image with a rule/formula from the study notes.
- Distractor design: All 3 incorrect options must represent realistic student misconceptions, inverted cause-and-effect, or intermediate step errors. Keep all 4 options similar in length and technical precision.
"""

    schema_instructions = """
Return valid JSON matching this exact schema:
[
  {
    "question": "Question text here",
    "options": ["Option A", "Option B", "Option C", "Option D"],
    "correct_index": 0,
    "explanation": "Clear explanation of why this answer is correct",
    "citation": "Exact supporting quote or page/figure reference from the study notes",
    "image_id": "img_0 or null"
  }
]
"""

    try:
        extracted_images = []
        gemini_contents = []
        chunks = []

        if filename.endswith((".png", ".jpg", ".jpeg")):
            clean_bytes, mime = prepare_image_asset(file_bytes)
            if not clean_bytes:
                return jsonify({"error": "Unsupported, too small, or corrupted image file."}), 400
            b64 = base64.b64encode(clean_bytes).decode("ascii")
            extracted_images.append({
                "id": "img_0",
                "page": 1,
                "mime": mime,
                "bytes": clean_bytes,
                "data_uri": f"data:{mime};base64,{b64}"
            })
            gemini_contents.append(f"""
Analyze the uploaded study image [Image ID: img_0] and generate 8 distinct multiple-choice questions based on the diagram, relationships, or visual data shown in it.
Set "image_id" to "img_0" for every question.
{difficulty_rules}
{schema_instructions}
""")
            gemini_contents.append(types.Part.from_bytes(data=clean_bytes, mime_type=mime))

        else:
            chunks, sampled_indices = extract_and_chunk(file_bytes, filename)

            if filename.endswith(".pdf"):
                extracted_images = extract_images_from_pdf(file_bytes, sampled_indices, max_images=2)

            image_guidance = difficulty_rules
            if extracted_images:
                image_guidance = f"""
IMPORTANT VISUAL INSTRUCTION:
The study material contains extracted figures/diagrams labeled with Image IDs (such as img_0, img_1).
Frame 3 to 4 of the 10 questions directly around those images and set "image_id" to that exact Image ID.
For questions answered purely from text, set "image_id" to null.
{difficulty_rules}
"""

            if chunks:
                if len(chunks) <= 5:
                    context_text = "\n\n".join(chunks)
                else:
                    doc_tag = f"{file.filename}_{random.randint(10000, 99999)}"
                    context_text = retrieve_context_via_vectors(chunks, doc_tag)
                prompt = f"""
Generate 10 distinct, non-repeating multiple-choice questions strictly based on the following study notes and attached images.
{image_guidance}

Study Notes:
{context_text}

{schema_instructions}
"""
                gemini_contents.append(prompt)

            elif filename.endswith(".pdf"):
                sampled_pdf, scan_indices = sample_scanned_pdf(file_bytes, max_pages=4)
                if not sampled_pdf:
                    return jsonify({"error": "This PDF contains no readable pages."}), 400
                if not extracted_images:
                    extracted_images = extract_images_from_pdf(file_bytes, scan_indices, max_images=2)
                pdf_part = types.Part.from_bytes(
                    data=sampled_pdf,
                    mime_type="application/pdf"
                )
                prompt = f"""
Read the scanned pages, text, and diagrams in this PDF and generate 10 distinct, non-repeating multiple-choice questions strictly based on the material shown.
{image_guidance}

{schema_instructions}
"""
                gemini_contents.extend([pdf_part, prompt])

            else:
                return jsonify({"error": "Could not extract readable text from this file."}), 400

            for img in extracted_images:
                gemini_contents.append(f"\n[Image ID: {img['id']} | Page {img['page']}]")
                gemini_contents.append(types.Part.from_bytes(data=img["bytes"], mime_type=img["mime"]))

        has_visuals = bool(extracted_images) or (not chunks and filename.endswith(".pdf"))
        budget = 256 if has_visuals else 0

        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=gemini_contents,
            config=types.GenerateContentConfig(
                system_instruction="You are a strict university examiner creating moderate-to-difficult analytical multiple-choice questions.",
                response_mime_type="application/json",
                temperature=0.5,
                thinking_config=types.ThinkingConfig(thinking_budget=budget)
            )
        )

        pool = json.loads(response.text.strip())
        image_map = {img["id"]: img["data_uri"] for img in extracted_images}

        for q in pool:
            img_id = q.get("image_id")
            q["image_data"] = image_map.get(img_id) if img_id in image_map else None

        visual_qs = [q for q in pool if q.get("image_data")]
        text_qs = [q for q in pool if not q.get("image_data")]

        selected = visual_qs[:3]
        needed = 5 - len(selected)
        if needed > 0:
            selected += random.sample(text_qs, min(len(text_qs), needed))
        if len(selected) < 5:
            leftovers = [q for q in pool if q not in selected]
            selected += random.sample(leftovers, min(len(leftovers), 5 - len(selected)))

        random.shuffle(selected)
        selected = shuffle_quiz_options(selected)

        preview_image = extracted_images[0]["data_uri"] if extracted_images else None
        quiz_id = save_quiz_to_db(file.filename, selected, preview_image)

        gc.collect()
        return jsonify({
            "quiz_id": quiz_id,
            "doc_name": file.filename,
            "preview_image": preview_image,
            "questions": selected
        })
    except Exception as e:
        gc.collect()
        return jsonify({"error": str(e)}), 500


@app.route("/quiz/<int:quiz_id>", methods=["GET"])
def load_saved_quiz(quiz_id):
    doc_name, questions, preview_image = get_quiz_from_db(quiz_id)
    if not questions:
        return jsonify({"error": "Saved quiz not found."}), 404
    questions = shuffle_quiz_options(questions)
    return jsonify({
        "quiz_id": quiz_id,
        "doc_name": doc_name,
        "preview_image": preview_image,
        "questions": questions
    })


@app.route("/save_attempt", methods=["POST"])
def save_attempt():
    data = request.get_json() or {}
    doc_name = data.get("doc_name", "Untitled Notes")
    answered = int(data.get("answered", 0))
    correct = int(data.get("correct", 0))
    total = int(data.get("total", 5))
    percentage = int(data.get("percentage", 0))
    preview_image = data.get("preview_image")

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO quiz_attempts (doc_name, answered, correct, total, percentage, preview_image)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (doc_name, answered, correct, total, percentage, preview_image)
        )

    return jsonify({"history": get_attempt_history(10)})


if __name__ == "__main__":
    app.run(debug=True, port=5000)