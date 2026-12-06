import re
import json
import hashlib
from functools import lru_cache
from langdetect import detect
from presidio_analyzer import AnalyzerEngine
from presidio_analyzer.nlp_engine import NlpEngineProvider
from app.custom_recognizers import (
    email_recognizer_en, email_recognizer_de,
    org_recognizer_en, org_recognizer_de,
    iban_recognizer_en, iban_recognizer_de,
    phone_recognizer_en, phone_recognizer_de,
    id_recognizer_en, id_recognizer_de,
)

UUID_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')

EMAIL_REGEX = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
ORG_REGEX = re.compile(r'(?:[A-Z][\w-]*\s){1,3}(?:GmbH|Inc|Ltd|AG|Corp|LLC|SE|Co|SA|SAS|SARL|BV|NV|Bank|Group|Partners|Solutions|Technologies)\b')
PHONE_REGEX = re.compile(r'\+\d{1,3}[\s.-]?\d{2,4}[\s.-]?\d{3,4}[\s.-]?\d{0,5}')
ORG_CONTEXT_WORDS = {"GmbH", "Inc", "Ltd", "AG", "Corp", "LLC", "SE", "Co", "SA", "company", "corporation", "founded"}
WEEKDAYS_DE = {"Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"}

# ponytail: lazy singleton — GLiNER loads transformer weights once, reused across requests
# Zero-shot labels: descriptive aliases including explicit forward/reversed-order and
# title-prefix semantics nudge the model to catch hyphenated, compound, Unicode and
# multi-token names (Anna Müller-Öztürk, Weber Hans reversed) without hardcoded rules.
_GLINER_LABELS = [
    "full name of a person",
    "person including hyphenated surname",
    "german person name with umlauts",
    "person name in forward order like Hans Weber",
    "person name in reversed order like Weber, Hans",
    "person name with title prefix like Dr. or Prof.",
    "person",
    "location",
    "organization",
]
_GLINER_MAP = {
    "full name of a person":                                "PERSON",
    "person including hyphenated surname":                  "PERSON",
    "german person name with umlauts":                      "PERSON",
    "person name in forward order like hans weber":         "PERSON",
    "person name in reversed order like weber, hans":       "PERSON",
    "person name with title prefix like dr. or prof.":      "PERSON",
    "person":                                               "PERSON",
    "location":                                             "LOCATION",
    "organization":                                         "ORGANIZATION",
}
_gliner_instance = None
_spacy_de_blank = None

def _get_gliner():
    global _gliner_instance
    if _gliner_instance is None:
        from gliner import GLiNER
        _gliner_instance = GLiNER.from_pretrained(
            "urchade/gliner_multi_pii-v1",
            revision="1fcf13e85f4eef5394e1fcd406cf2ca9ea82351d",
        )
    return _gliner_instance

def _get_spacy_de():
    """Blank German tokenizer — ships with spacy[de], ~1 MB, loads once.
    Used only for abbreviation detection (knows Prof./Dr./z.B. are not sentence ends)."""
    global _spacy_de_blank
    if _spacy_de_blank is None:
        import spacy
        _spacy_de_blank = spacy.blank("de")
    return _spacy_de_blank

def _strip_abbrev_periods(text: str) -> str:
    """Layer 1: ask spaCy which periods are inside abbreviations (Prof., Dr.) and swap
    them to space. Length preserved → GLiNER span offsets map 1:1 to original text.
    GLiNER no longer sees sentence boundaries inside titles."""
    try:
        doc = _get_spacy_de()(text)
    except Exception:
        return text
    out = list(text)
    n = len(doc)
    for i, token in enumerate(doc):
        # Token with period glued to it + not the final token = spaCy classified it as abbreviation
        if token.text.endswith(".") and len(token.text) > 1 and i < n - 1:
            pos = token.idx + len(token.text) - 1
            if 0 <= pos < len(text) and text[pos] == ".":
                out[pos] = " "
    return "".join(out)

@lru_cache(maxsize=4)
def build_analyzer(language: str) -> AnalyzerEngine:
    if language == "de":
        provider = NlpEngineProvider(nlp_configuration={
            "nlp_engine_name": "spacy",
            # ponytail: lg catches short names + disambiguation md misses; trf has no NER in de
            "models": [{"lang_code": "de", "model_name": "de_core_news_lg"}],
        })
        recognizers = [email_recognizer_de, org_recognizer_de, iban_recognizer_de, phone_recognizer_de]
    else:
        provider = NlpEngineProvider(nlp_configuration={
            "nlp_engine_name": "spacy",
            "models": [{"lang_code": "en", "model_name": "en_core_web_md"}],
        })
        recognizers = [email_recognizer_en, org_recognizer_en, iban_recognizer_en, phone_recognizer_en]

    analyzer = AnalyzerEngine(nlp_engine=provider.create_engine())
    for r in recognizers:
        analyzer.registry.add_recognizer(r)
    return analyzer

def strip_markdown(text: str):
   
    result = []
    pos_map = []
    i = 0
    while i < len(text):
        if text[i:i+2] in ('**', '__'):
            i += 2
        elif text[i] in ('*', '_', '`'):
            i += 1
        else:
            result.append(text[i])
            pos_map.append(i)
            i += 1
    return ''.join(result), pos_map

def generate_token(entity_type: str, value: str) -> str:
    h = hashlib.sha256(value.encode()).hexdigest()[:8]
    return f"{entity_type}_{h}"

def trim_org_results(results, text):
    kept = []
    for r in results:
        if r.entity_type == "ORGANIZATION":
            span = text[r.start:r.end]
            m = ORG_REGEX.search(span)
            if m:
                new_start = r.start + m.start()
                new_end = r.start + m.end()
                r.start = new_start
                r.end = new_end
            kept.append(r)  # always keep — spaCy already validated
        else:
            kept.append(r)
    return kept

def has_org_context(text, start, end):
    surrounding = text[max(0, start-60):end+60]
    return any(word in surrounding for word in ORG_CONTEXT_WORDS)

def filter_overlaps(results):
    # ponytail: regex-family wins first, then higher NER score, then longer span
    regex_types = {"EMAIL_ADDRESS", "IBAN_CODE", "PHONE_NUMBER", "ID", "ORGANIZATION"}
    results = sorted(results, key=lambda x: (
        0 if x.entity_type in regex_types else 1,
        -getattr(x, "score", 0),
        -(x.end - x.start),
    ))
    filtered = []
    for r in results:
        if not any(r.start < k.end and r.end > k.start for k in filtered):
            filtered.append(r)
    return filtered

def detect_entities(text: str, language: str = None, enabled_types=None) -> list:
   
    try:
        if language is None:
            language = detect(text)
        if language not in ["en", "de"]:
            language = "en"
    except:
        language = "en"

    original_text = text
    entities = []

    if not enabled_types or "EMAIL_ADDRESS" in enabled_types:
        for match in EMAIL_REGEX.finditer(original_text):
            entities.append({"start": match.start(), "end": match.end(), "type": "EMAIL_ADDRESS"})
    if not enabled_types or "PHONE_NUMBER" in enabled_types:
        for match in PHONE_REGEX.finditer(original_text):
            entities.append({"start": match.start(), "end": match.end(), "type": "PHONE_NUMBER"})

    # Layer 3 — Ensemble over 3 contextual framings. Each pass hands GLiNER the same
    # text seen through a different lens; union via filter_overlaps keeps the longest.
    #   framing 1 — raw text (baseline)
    #   framing 2 — spaCy-abbrev-stripped text (Layer 1): titles don't break sentences
    #   framing 3 — prefix-framed: primes name-detection, offset-shifted on map-back
    def _run_gliner(txt, offset_shift=0):
        try:
            for h in _get_gliner().predict_entities(txt, _GLINER_LABELS, threshold=0.4):
                start = h["start"] - offset_shift
                end   = h["end"]   - offset_shift
                if start < 0 or end > len(original_text) or start >= end: continue
                span = original_text[start:end]
                if re.match(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4})+", span): continue
                ptype = _GLINER_MAP.get(h["label"].lower())
                if ptype and (not enabled_types or ptype in enabled_types):
                    entities.append({"start": start, "end": end,
                                     "type": ptype, "score": h["score"]})
        except Exception:
            pass  # GLiNER failure is non-fatal; Presidio NER still runs as fallback

    _run_gliner(original_text)
    _abbrev_stripped = _strip_abbrev_periods(original_text)
    if _abbrev_stripped != original_text:
        _run_gliner(_abbrev_stripped)
    _prefix = "Dokument. Namen identifizieren:\n"
    _run_gliner(_prefix + original_text, offset_shift=len(_prefix))

    # framing 4 — markdown-stripped raw text: **Lena Vogt** → "Lena Vogt" before NER.
    # strip_markdown returns a pos_map so we can translate GLiNER hits back to original offsets.
    _md_stripped, _md_pos_map = strip_markdown(original_text)
    if _md_stripped != original_text:
        try:
            for h in _get_gliner().predict_entities(_md_stripped, _GLINER_LABELS, threshold=0.4):
                si, ei = h["start"], h["end"] - 1
                if si >= len(_md_pos_map) or ei >= len(_md_pos_map):
                    continue
                orig_start = _md_pos_map[si]
                orig_end   = _md_pos_map[ei] + 1
                if orig_start < 0 or orig_end > len(original_text) or orig_start >= orig_end:
                    continue
                span = original_text[orig_start:orig_end]
                if re.match(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4})+", span):
                    continue
                ptype = _GLINER_MAP.get(h["label"].lower())
                if ptype and (not enabled_types or ptype in enabled_types):
                    entities.append({"start": orig_start, "end": orig_end,
                                     "type": ptype, "score": h["score"]})
        except Exception:
            pass

    # framing 5 — pipe-stripped text: "| Maria Huber |" → " Maria Huber "
    # Handles markdown table cells. | → space preserves length → 1:1 offset mapping.
    if '|' in original_text:
        _run_gliner(original_text.replace('|', ' '))

    email_matches = list(EMAIL_REGEX.finditer(original_text))
    phone_matches = list(PHONE_REGEX.finditer(original_text))
    all_matches = sorted(email_matches + phone_matches, key=lambda x: x.start())

    text_copy = original_text
    replacement_info = []
    offset = 0

    for match in all_matches:
        entity_type = "EMAIL_ADDRESS" if match.re == EMAIL_REGEX else "PHONE_NUMBER"
        token = generate_token(entity_type, match.group(0))

        original_start = match.start()
        original_end = match.end()
        token_start = original_start + offset
        token_end = token_start + len(token)

        replacement_info.append((original_start, original_end, token_start, token_end))

        text_copy = text_copy[:original_start + offset] + token + text_copy[original_end + offset:]
        offset += len(token) - (original_end - original_start)

    stripped_text, pos_map = strip_markdown(text_copy)

    analyzer = build_analyzer(language)
    results = analyzer.analyze(
        text=stripped_text,
        language=language,
        entities=["IBAN_CODE", "ORGANIZATION", "PERSON", "LOCATION", "ID"],
        score_threshold=0.5,
    )
    if enabled_types:
        results = [r for r in results if r.entity_type in enabled_types]
    # ponytail: German weekdays keep triggering LOCATION in spaCy — hardcoded denylist
    results = [r for r in results if stripped_text[r.start:r.end] not in WEEKDAYS_DE]
    results = trim_org_results(results, stripped_text)
    results = [
        r for r in results
        if not (
            r.entity_type == "ORGANIZATION" and (
                stripped_text[r.start].islower() or
                r.score <= 0.85
            )
        )
    ]
    results = filter_overlaps(results)

    for r in results:
        pos_in_copy_start = pos_map[r.start]
        pos_in_copy_end = pos_map[r.end - 1] + 1

        span_in_copy = text_copy[pos_in_copy_start:pos_in_copy_end]
        if span_in_copy.startswith(("EMAIL_ADDRESS_", "PHONE_NUMBER_")):
            continue

        pos_in_original_start = pos_in_copy_start
        pos_in_original_end = pos_in_copy_end

        for orig_start, orig_end, token_start, token_end in replacement_info:
            if token_end <= pos_in_copy_start:
                original_length = orig_end - orig_start
                token_length = token_end - token_start
                pos_in_original_start -= (token_length - original_length)
                pos_in_original_end -= (token_length - original_length)
            elif token_start < pos_in_copy_end and token_end > pos_in_copy_start:
                pos_in_original_start = None
                break

        if pos_in_original_start is not None:
            entities.append({"start": pos_in_original_start, "end": pos_in_original_end, "type": r.entity_type})

    # Fix B — reversed-order merge: German/vendor "Lastname, Firstname" convention
    # (Adelbach, Lasse / Müller, Hans-Peter). GLiNER wasn't trained on this, so if we
    # see a Cap,⎵Cap pattern touching any existing PERSON span, treat the whole pattern
    # as one PERSON and drop sub-entities (LOCATION/ORG) inside it.
    _REV_ORDER_RE = re.compile(r"[A-ZÄÖÜÀ-Þ][\wäöüß\-À-ÿ]+,\s[A-ZÄÖÜÀ-Þ][\wäöüß\-À-ÿ]+")
    for _m in _REV_ORDER_RE.finditer(original_text):
        _ms, _me = _m.start(), _m.end()
        if any(e.get("type") == "PERSON" and e["start"] < _me and e["end"] > _ms for e in entities):
            entities = [e for e in entities
                        if not (e["start"] >= _ms and e["end"] <= _me)]
            entities.append({"start": _ms, "end": _me, "type": "PERSON", "score": 0.9})

    entities = sorted(entities, key=lambda x: (x["start"], -(x["end"] - x["start"])))
    filtered = []
    for e in entities:
        overlap = False
        for f in filtered:
            if e["start"] < f["end"] and e["end"] > f["start"]:
                overlap = True
                break
        if not overlap:
            filtered.append(e)

    _UUID_FRAG = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4})+")
    filtered = [e for e in filtered if not _UUID_FRAG.match(re.sub(r"\s+", "", original_text[e["start"]:e["end"]]))]
    return sorted(filtered, key=lambda x: x["start"])


_JSON_DECODER = json.JSONDecoder()


_NER_PRIME = "Name: "
_NER_PRIME_LEN = len(_NER_PRIME)
# Keys that signal the value is a person name, regardless of GLiNER confidence.
_NAME_KEY_RE = re.compile(r'\b(?:name|namen|person|lead|sender|recipient|owner|contact)\b', re.IGNORECASE)
# Shape: 2-4 capital-initial words, second char lowercase (excludes abbreviations like AG, GmbH).
_PERSON_SHAPE_RE = re.compile(
    r'^[A-ZÄÖÜ][a-zäöüß][A-Za-zäöüÄÖÜß\-]*'
    r'(?:\s+[A-ZÄÖÜ][a-zäöüß][A-Za-zäöüÄÖÜß\-]*){1,3}$'
)


def _walk_json(node, session_id: str, store: dict, enabled_types=None, parent_key: str = ""):
    """Recursively pseudonymize string leaves; keys, UUIDs, non-strings pass through."""
    if isinstance(node, dict):
        return {k: _walk_json(v, session_id, store, enabled_types, parent_key=k) for k, v in node.items()}
    if isinstance(node, list):
        return [_walk_json(v, session_id, store, enabled_types, parent_key) for v in node]
    if isinstance(node, str):
        if UUID_RE.match(node):
            return node
        words = node.split()
        is_short = 1 <= len(words) <= 4 and '\n' not in node
        is_name_key = bool(_NAME_KEY_RE.search(parent_key))
        if is_short:
            primed = _NER_PRIME + node
            result = _pseudonymize_flat(primed, session_id, store, enabled_types)
            result = result[_NER_PRIME_LEN:] if result.startswith(_NER_PRIME) else \
                     _pseudonymize_flat(node, session_id, store, enabled_types)
            # Key-aware fallback: if NER didn't fire but key says "name" and value looks
            # like a person (2-4 capitalized words), force a PERSON token.
            if result == node and is_name_key and _PERSON_SHAPE_RE.match(node):
                if not enabled_types or "PERSON" in enabled_types:
                    token = generate_token("PERSON", node)
                    store.setdefault(session_id, {})[token] = node
                    return token
            return result
        return _pseudonymize_flat(node, session_id, store, enabled_types)
    return node


def _pseudo_json_fragments(text: str, session_id: str, store: dict, enabled_types=None) -> str:
    """Find embedded JSON objects/arrays in prose text at any nesting depth.

    Uses json.JSONDecoder.raw_decode() to find valid JSON starting at each { or [ char.
    This correctly handles arbitrarily nested structures unlike the previous regex approach.
    """
    result: list[str] = []
    pos = 0
    while pos < len(text):
        c = text[pos]
        if c in '{[':
            try:
                obj, end = _JSON_DECODER.raw_decode(text, pos)
                if isinstance(obj, (dict, list)):
                    result.append(json.dumps(_walk_json(obj, session_id, store, enabled_types),
                                             ensure_ascii=False))
                    pos = end
                    continue
            except (ValueError, json.JSONDecodeError):
                pass
        result.append(c)
        pos += 1
    return ''.join(result)


def pseudonymize(text: str, session_id: str, store: dict, enabled_types=None) -> str:
    # Fast path: whole text is valid JSON — tree-walk string leaves directly.
    try:
        obj = json.loads(text)
        if isinstance(obj, (dict, list)):
            return json.dumps(_walk_json(obj, session_id, store, enabled_types), ensure_ascii=False)
    except (ValueError, TypeError):
        pass

    # Prose + embedded JSON: pseudonymize string values inside any JSON fragments first,
    # then run flat NER on the remaining text. This fixes the core issue where NER misses
    # names inside {"name": "Anna Schmidt"} context (confidence drops with JSON syntax).
    text = _pseudo_json_fragments(text, session_id, store, enabled_types)

    return _pseudonymize_flat(text, session_id, store, enabled_types)


def _pseudonymize_flat(text: str, session_id: str, store: dict, enabled_types=None) -> str:
    try:
        lang = detect(text)
        if lang not in ["en", "de"]:
            lang = "en"
    except:
        lang = "en"

    mapping = store.setdefault(session_id, {})

    entities = detect_entities(text, lang, enabled_types=enabled_types)

    entities = sorted(entities, key=lambda x: x["start"], reverse=True)

    for entity in entities:
        # ponytail: NER sometimes includes trailing possessive 's or punctuation in the span
        # (e.g. "Max Mustermann's"), which produces a different sha256 than the clean form
        # and mints a second token for the same person within one message.
        span = text[entity["start"]:entity["end"]]
        trim = re.search(r"(['’]s|[.,;:!?]+)$", span)
        if trim:
            entity["end"] -= len(trim.group(0))
        original = text[entity["start"]:entity["end"]]
        token = generate_token(entity["type"], original)
        mapping[token] = original
        text = text[:entity["start"]] + token + text[entity["end"]:]

    # Fallback: apply existing session mapping to catch entities Presidio missed
    # (e.g. same PII detected on turn 1 but missed by NER on turn 2's history text).
    # Longest-first so multi-word originals ("Max Mustermann") replace before substrings ("Max").
    # Word-boundary regex to avoid partial matches inside other words.
    if mapping:
        for token, original in sorted(mapping.items(), key=lambda kv: len(kv[1]), reverse=True):
            if not original or original not in text:
                continue
            pattern = r'(?<![A-Za-z0-9_])' + re.escape(original) + r'(?![A-Za-z0-9_])'
            text = re.sub(pattern, token, text)

    return text
