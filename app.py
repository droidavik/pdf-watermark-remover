"""
PDF Watermark Remover — Flask Web App (Production)
===================================================
Local:  python app.py  →  http://localhost:5000
Cloud:  Deployed via Render.com (see render.yaml)
"""

import os, re, io, hashlib, time, tempfile
import fitz
from flask import Flask, request, send_file, jsonify, render_template

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 25 * 1024 * 1024
app.secret_key = os.environ.get('SECRET_KEY', 'wm-remover-key-2024')

TEMP_DIR = tempfile.gettempdir()

COMMON_WATERMARKS = [
    "DRAFT", "CONFIDENTIAL", "SAMPLE", "WATERMARK", "COPY",
    "DO NOT COPY", "FOR REVIEW", "INTERNAL", "RESTRICTED",
    "TOP SECRET", "CLASSIFIED", "NOT FOR DISTRIBUTION",
    "PREVIEW", "SPECIMEN", "VOID", "CANCELLED", "PAID",
    "RECEIVED", "APPROVED", "REJECTED", "PENDING", "DUPLICATE",
]

COMPANION_PATTERNS = [
    r'^\w{3}-\d{2}-\d{4}',
    r'^\d{1,2}-\d{2}-\d{4}',
    r'^\d{1,2}:\d{2}(:\d{2})?',
    r'^\d{4,6}$',
    r'^[A-Z]+-\d{2}-\d{4}\s+\d{2}',
]

def is_companion_text(text):
    return any(re.match(p, text.strip(), re.IGNORECASE) for p in COMPANION_PATTERNS)

def stream_contains_watermark(stream_bytes, terms):
    try:
        text = stream_bytes.decode('latin-1', errors='replace').upper()
    except Exception:
        return False
    return any(t in text for t in terms)

def stream_is_only_watermark(stream_bytes, terms):
    try:
        text = stream_bytes.decode('latin-1', errors='replace')
    except Exception:
        return False
    bt_blocks = re.findall(r'BT\b(.*?)\bET', text, re.DOTALL)
    if not bt_blocks:
        return False
    terms_upper = [t.upper() for t in terms]
    for block in bt_blocks:
        literals = re.findall(r'\(((?:[^()\\]|\\.)*)\)', block)
        for lit in literals:
            lit_clean = re.sub(r'\\(.)', r'\1', lit).strip()
            if not lit_clean:
                continue
            lit_upper = lit_clean.upper()
            if any(t in lit_upper for t in terms_upper):
                continue
            if is_companion_text(lit_clean):
                continue
            return False
    return True

def remove_watermarks(pdf_bytes, watermark_text=None):
    terms = list(COMMON_WATERMARKS)
    if watermark_text:
        terms.insert(0, watermark_text.strip().upper())

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    log = []
    total_removed = 0

    for page_num, page in enumerate(doc):
        page_removed = 0

        for cxref in page.get_contents():
            try:
                stream = doc.xref_stream(cxref)
                if not stream:
                    continue
                if stream_contains_watermark(stream, terms) and \
                   stream_is_only_watermark(stream, terms):
                    doc.update_stream(cxref, b"")
                    page_removed += 1
                    log.append({"page": page_num+1, "type": "stream",
                                "msg": f"Removed watermark stream (xref {cxref})"})
            except Exception as e:
                log.append({"page": page_num+1, "type": "error", "msg": str(e)})

        raw = page.get_text("rawdict", flags=fitz.TEXT_PRESERVE_WHITESPACE)
        redact_rects = []
        for block in raw.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                spans = line.get("spans", [])
                combined = "".join(s.get("text", "") for s in spans).strip().upper()
                if any(t in combined for t in terms):
                    bboxes = [fitz.Rect(s["bbox"]) for s in spans if s.get("bbox")]
                    if bboxes:
                        lr = bboxes[0]
                        for r in bboxes[1:]:
                            lr |= r
                        redact_rects.append(lr + (-1, -2, 1, 2))
        if redact_rects:
            for rect in redact_rects:
                page.add_redact_annot(rect, fill=None, cross_out=False)
            page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)
            page_removed += len(redact_rects)
            log.append({"page": page_num+1, "type": "redact",
                        "msg": f"Redacted {len(redact_rects)} text element(s)"})

        to_delete = []
        for annot in page.annots():
            info = annot.info
            combined = (info.get("content","") + info.get("title","")).upper()
            if any(t in combined for t in terms):
                to_delete.append(annot)
        for annot in to_delete:
            page.delete_annot(annot)
            page_removed += 1
            log.append({"page": page_num+1, "type": "annot", "msg": "Removed watermark annotation"})

        try:
            for xref, name, invoker, *_ in page.get_xobjects():
                xobj_str = doc.xref_object(xref)
                if "/Form" in xobj_str and (
                    re.search(r'/ca\s+0\.[0-3]', xobj_str, re.IGNORECASE) or
                    "/Multiply" in xobj_str
                ):
                    try:
                        doc.update_stream(xref, b"")
                        page_removed += 1
                        log.append({"page": page_num+1, "type": "xobj", "msg": "Removed XObject overlay"})
                    except Exception:
                        pass
        except Exception:
            pass

        if page_removed == 0:
            log.append({"page": page_num+1, "type": "info", "msg": "No watermark found"})

        total_removed += page_removed

    out_buf = io.BytesIO()
    doc.save(out_buf, garbage=4, deflate=True)
    doc.close()
    out_buf.seek(0)
    return out_buf, total_removed, log


@app.route('/')
def index():
    return render_template('index.html')

@app.route('/preview', methods=['POST'])
def preview():
    if 'pdf' not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    f = request.files['pdf']
    if not f.filename.lower().endswith('.pdf'):
        return jsonify({"error": "Please upload a PDF file"}), 400
    wm_text = request.form.get('watermark_text', '').strip() or None
    pdf_bytes = f.read()
    try:
        out_buf, count, log = remove_watermarks(pdf_bytes, wm_text)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    token = hashlib.md5(f"{time.time()}{os.getpid()}".encode()).hexdigest()[:10]
    tmp_path = os.path.join(TEMP_DIR, f"wm_{token}.pdf")
    with open(tmp_path, 'wb') as fp:
        fp.write(out_buf.read())
    out_name = os.path.splitext(f.filename)[0] + '_clean.pdf'
    return jsonify({"count": count, "log": log, "token": token, "filename": out_name})

@app.route('/download/<token>')
def download(token):
    if not re.match(r'^[a-f0-9]{10}$', token):
        return "Invalid token", 400
    tmp_path = os.path.join(TEMP_DIR, f"wm_{token}.pdf")
    if not os.path.exists(tmp_path):
        return "File expired. Please process again.", 404
    filename = request.args.get('name', 'cleaned.pdf')
    response = send_file(tmp_path, mimetype='application/pdf',
                         as_attachment=True, download_name=filename)
    @response.call_on_close
    def cleanup():
        try: os.remove(tmp_path)
        except: pass
    return response

if __name__ == '__main__':
    print("\n🚀  PDF Watermark Remover running at http://localhost:5000\n")
    app.run(debug=False, host='0.0.0.0', port=5000)
