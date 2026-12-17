import csv
import io
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\ufeff]")
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_SENTENCE_BOUNDARY_RE = re.compile(r"([.!?…]+[\"'”’)\]]*)\s+")
_CLAUSE_BOUNDARY_RE = re.compile(r"([,;:—–]+[\"'”’)\]]*)\s+")


def normalize_text(text: str) -> str:
    """Clean up control chars, weird whitespace, and normalize line endings."""
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    s = _CONTROL_CHARS_RE.sub("", s)
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in s.split("\n")]
    s = "\n".join(lines)
    s = _MULTI_NEWLINE_RE.sub("\n\n", s)
    return s.strip()


def apply_pronunciation_dict(text: str, entries: List[Dict[str, Any]]) -> str:
    """Apply enabled pronunciation dictionary replacements."""
    if not text or not entries:
        return text
    result = text
    for entry in entries:
        if not entry.get("enabled", True):
            continue
        src = entry.get("source_term", "")
        rep = entry.get("replacement", "")
        if not src:
            continue
        flags = 0 if entry.get("case_sensitive") else re.IGNORECASE
        try:
            if entry.get("is_regex"):
                result = re.sub(src, rep, result, flags=flags)
            else:
                # Use word boundaries if source starts & ends with word characters
                escaped = re.escape(src)
                if re.match(r"^\w", src, re.UNICODE) and re.search(r"\w$", src, re.UNICODE):
                    pattern = rf"(?<!\w){escaped}(?!\w)"
                else:
                    pattern = escaped
                result = re.sub(pattern, lambda _: rep, result, flags=flags)
        except re.error:
            continue
    return result


def _split_preserving_delimiter(text: str, pattern: re.Pattern) -> List[str]:
    """Split text on regex capturing trailing punctuation/quotes and re-attach to preceding segment."""
    parts = pattern.split(text)
    if len(parts) == 1:
        s = parts[0].strip()
        return [s] if s else []
    result: List[str] = []
    i = 0
    while i < len(parts):
        seg = parts[i]
        if i + 1 < len(parts):
            seg = f"{seg}{parts[i + 1]}"
        seg = seg.strip()
        if seg:
            result.append(seg)
        i += 2
    return result


def split_sentences(paragraph: str) -> List[str]:
    """Split a paragraph into sentences without losing punctuation or closing quotes."""
    return _split_preserving_delimiter(paragraph, _SENTENCE_BOUNDARY_RE)


def _split_long_piece(piece: str, max_chars: int) -> List[str]:
    """Split a single overly long sentence without cutting mid-word or losing any text."""
    if len(piece) <= max_chars:
        return [piece]

    # Try splitting by clause punctuation (, ; : —) first
    subparts = _split_preserving_delimiter(piece, _CLAUSE_BOUNDARY_RE)
    chunks: List[str] = []
    buf = ""
    for part in subparts:
        part = part.strip()
        if not part:
            continue
        if len(part) <= max_chars:
            candidate = f"{buf} {part}".strip() if buf else part
            if len(candidate) <= max_chars:
                buf = candidate
            else:
                if buf:
                    chunks.append(buf)
                buf = part
        else:
            if buf:
                chunks.append(buf)
                buf = ""
            # Split by words without cutting mid-word
            words = part.split(" ")
            wbuf = ""
            for w in words:
                if not w:
                    continue
                if len(w) > max_chars:
                    if wbuf:
                        chunks.append(wbuf)
                        wbuf = ""
                    # Only hard-split if a single contiguous token exceeds max_chars
                    for i in range(0, len(w), max_chars):
                        chunks.append(w[i : i + max_chars])
                else:
                    cand = f"{wbuf} {w}".strip() if wbuf else w
                    if len(cand) <= max_chars:
                        wbuf = cand
                    else:
                        chunks.append(wbuf)
                        wbuf = w
            if wbuf:
                buf = wbuf
    if buf:
        chunks.append(buf)
    return chunks


def smart_chunk_text(text: str, max_chars: int = 3000) -> List[str]:
    """
    Split text into chunks <= max_chars respecting paragraph and sentence boundaries.
    Packs chunks greedily near max_chars to minimize API calls.
    Never cuts mid-sentence (unless a single sentence > max_chars) and never cuts mid-word.
    Lossless: no words or characters are dropped.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    max_chars = max(50, int(max_chars))
    if len(cleaned) <= max_chars:
        return [cleaned]

    paragraphs = [p.strip() for p in cleaned.split("\n") if p.strip()]
    chunks: List[str] = []
    current = ""

    for para in paragraphs:
        if len(para) <= max_chars:
            candidate = f"{current}\n{para}".strip() if current else para
            if len(candidate) <= max_chars:
                current = candidate
            else:
                if current:
                    chunks.append(current)
                current = para
        else:
            # Split long paragraph into complete sentences
            sentences = split_sentences(para)
            first_sent_of_para = True
            for sent in sentences:
                pieces = _split_long_piece(sent, max_chars) if len(sent) > max_chars else [sent]
                for piece in pieces:
                    if current:
                        sep = "\n" if first_sent_of_para else " "
                        candidate = f"{current}{sep}{piece}"
                    else:
                        candidate = piece
                    first_sent_of_para = False
                    if len(candidate) <= max_chars:
                        current = candidate
                    else:
                        if current:
                            chunks.append(current)
                        current = piece
    if current:
        chunks.append(current)
    return chunks


def smart_take_chunk(text: str, max_chars: int) -> Tuple[str, str]:
    """
    Take the longest clean prefix of `text` with length <= max_chars,
    respecting paragraph/sentence/clause/word boundaries.
    Returns (taken_chunk, remaining_text).
    Used for quota-adaptive slicing when an account has limited remaining characters.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return "", ""
    max_chars = max(50, int(max_chars))
    if len(cleaned) <= max_chars:
        return cleaned, ""

    # Split into atomic units (paragraphs -> sentences -> clause/word pieces if > max_chars)
    # preserving paragraph breaks between units
    paragraphs = [p.strip() for p in cleaned.split("\n") if p.strip()]
    units: List[Tuple[str, str]] = []  # (separator_before, unit_text)
    for p_idx, para in enumerate(paragraphs):
        sentences = split_sentences(para)
        for s_idx, sent in enumerate(sentences):
            pieces = _split_long_piece(sent, max_chars) if len(sent) > max_chars else [sent]
            for pc_idx, pc in enumerate(pieces):
                sep = "\n" if (s_idx == 0 and pc_idx == 0 and p_idx > 0) else " "
                units.append((sep, pc))

    taken = ""
    cut_idx = 0
    for idx, (sep, unit) in enumerate(units):
        cand = f"{taken}{sep}{unit}" if taken else unit
        if len(cand) <= max_chars:
            taken = cand
            cut_idx = idx + 1
        else:
            break

    if not taken and units:
        # Safety fallback if first unit somehow exceeded max_chars
        taken = units[0][1][:max_chars]
        cut_idx = 1

    # Reconstruct remainder preserving separators
    rem_parts: List[str] = []
    for idx in range(cut_idx, len(units)):
        sep, unit = units[idx]
        if not rem_parts:
            rem_parts.append(unit)
        else:
            rem_parts.append(f"{sep}{unit}")
    remainder = "".join(rem_parts).strip()
    return taken.strip(), remainder


def preprocess_and_chunk(
    text: str,
    max_chars: int = 3000,
    do_normalize: bool = True,
    dictionary_entries: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    processed = normalize_text(text) if do_normalize else (text or "").strip()
    if dictionary_entries:
        processed = apply_pronunciation_dict(processed, dictionary_entries)
    chunks = smart_chunk_text(processed, max_chars=max_chars)
    return {
        "processed_text": processed,
        "char_count": len(processed),
        "chunks": chunks,
        "chunk_count": len(chunks),
    }


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1258", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_uploaded_file(filename: str, raw_bytes: bytes, split_mode: str = "auto") -> List[Dict[str, str]]:
    """
    Parse .txt, .docx, .csv, .xlsx into a list of batch items: [{"title": ..., "text": ...}].
    """
    ext = Path(filename or "").suffix.lower()
    stem = Path(filename or "file").stem

    if ext == ".txt":
        content = _decode_bytes(raw_bytes)
        if split_mode == "lines":
            lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
            return [{"title": f"{stem}_{i+1:03d}", "text": ln} for i, ln in enumerate(lines)]
        if split_mode == "paragraphs":
            paras = [p.strip() for p in re.split(r"\n\s*\n", content) if p.strip()]
            return [{"title": f"{stem}_{i+1:03d}", "text": p} for i, p in enumerate(paras)]
        # Default auto: if file has short lines (e.g. list of names), keep as single or split by blank line
        stripped = content.strip()
        return [{"title": stem, "text": stripped}] if stripped else []

    if ext == ".docx":
        try:
            from docx import Document
        except ImportError as exc:
            raise RuntimeError("Thiếu thư viện python-docx. Hãy cài đặt: pip install python-docx") from exc
        doc = Document(io.BytesIO(raw_bytes))
        paras = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        if split_mode == "paragraphs":
            return [{"title": f"{stem}_{i+1:03d}", "text": p} for i, p in enumerate(paras)]
        full_text = "\n".join(paras).strip()
        return [{"title": stem, "text": full_text}] if full_text else []

    if ext == ".csv":
        content = _decode_bytes(raw_bytes)
        reader = csv.reader(io.StringIO(content))
        rows = [r for r in reader if any(cell.strip() for cell in r)]
        if not rows:
            return []
        # Detect header row
        first_lower = [c.strip().lower() for c in rows[0]]
        has_header = any(h in ("text", "content", "noi_dung", "nội dung", "title", "filename") for h in first_lower)
        start_idx = 1 if has_header else 0
        text_col = 0
        title_col = -1
        if has_header:
            for idx, col in enumerate(first_lower):
                if col in ("text", "content", "noi_dung", "nội dung"):
                    text_col = idx
                elif col in ("title", "filename", "name", "tieu_de", "tiêu đề"):
                    title_col = idx
        elif len(rows[0]) >= 2:
            title_col = 0
            text_col = 1

        items: List[Dict[str, str]] = []
        for i, row in enumerate(rows[start_idx:], start=1):
            text_val = row[text_col].strip() if text_col < len(row) else ""
            if not text_val:
                continue
            title_val = row[title_col].strip() if (title_col >= 0 and title_col < len(row) and row[title_col].strip()) else f"{stem}_{i:03d}"
            items.append({"title": title_val, "text": text_val})
        return items

    if ext in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError as exc:
            raise RuntimeError("Thiếu thư viện openpyxl. Hãy cài đặt: pip install openpyxl") from exc
        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        ws = wb.active
        rows = []
        for row in ws.iter_rows(values_only=True):
            vals = [str(c).strip() if c is not None else "" for c in row]
            if any(vals):
                rows.append(vals)
        wb.close()
        if not rows:
            return []
        first_lower = [c.lower() for c in rows[0]]
        has_header = any(h in ("text", "content", "noi_dung", "nội dung", "title", "filename") for h in first_lower)
        start_idx = 1 if has_header else 0
        text_col = 0
        title_col = -1
        if has_header:
            for idx, col in enumerate(first_lower):
                if col in ("text", "content", "noi_dung", "nội dung"):
                    text_col = idx
                elif col in ("title", "filename", "name", "tieu_de", "tiêu đề"):
                    title_col = idx
        elif len(rows[0]) >= 2:
            title_col = 0
            text_col = 1

        items = []
        for i, row in enumerate(rows[start_idx:], start=1):
            text_val = row[text_col] if text_col < len(row) else ""
            if not text_val:
                continue
            title_val = row[title_col] if (title_col >= 0 and title_col < len(row) and row[title_col]) else f"{stem}_{i:03d}"
            items.append({"title": title_val, "text": text_val})
        return items

    raise ValueError(f"Định dạng file '{ext}' chưa được hỗ trợ. Hỗ trợ: .txt, .docx, .csv, .xlsx")
