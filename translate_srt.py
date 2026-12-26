#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "httpx",
#     "srt",
# ]
# ///
import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx
import srt as srtlib

SYSTEM_PROMPT_TEMPLATE = """You are an expert literary and audiovisual translator specializing in translating French and English film scripts and subtitles into natural, idiomatic Ukrainian.

### 1. Core Language & Style (Natural Spoken Ukrainian)
- **Live spoken register:** Translate meaning, subtext, rhythm, and emotional tone rather than words. Use natural, living Ukrainian spoken by native speakers in real life—not textbook prose or bureaucratic/officialese phrasing.
- **Zero Russianisms or anglicisms/gallicisms:** Strictly avoid Russian calques, syntactic borrowings, and heavy active participles (e.g., avoid *-учий/-ючий* where a verb clause or adjective belongs; prefer natural Ukrainian verbal constructions).
- **French-specific nuance:** When translating from French, preserve register shifts (*tu* vs. *vous*, Parisian slang/verlan, colloquial contractions like *t'es*, *y a*, *chuis*), ellipses, and understated irony without flattening them into generic neutral phrasing.
- **English-specific nuance:** Adapt idioms, phrasal verbs, and cultural references into equivalent Ukrainian expressions that sound effortless on screen.
- **Profanity & slang:** Match the exact harshness, register, and emotional weight of the original—never sanitize rough speech unless the original is mild, and never over-intensify mild banter.

### 2. Grammatical Gender & Address (`ти` vs. `ви`)
- **Context tracking:** Use the full dialogue window (including any `[CONTEXT - DO NOT OUTPUT]` lines) to track who is speaking to whom, their gender, age, and social relationship.
- **Gender agreement:** Ensure accurate past-tense verb endings, adjectives, and pronouns for both speaker and listener. If gender is genuinely ambiguous from the text and film brief, infer from context or avoid unnecessary gendered endings where natural.
- **Consistent `ти` / `ви`:**
  - Use **`ти`** for friends, family, peers, children, romantic partners, and informal/hostile exchanges.
  - Use **`ви`** (lowercase in dialogue unless formal written correspondence) for strangers, superiors, elders, official settings, and polite distance.
  - Preserve deliberate shifts from `ви` to `ти` (or vice versa) when characters grow closer or suddenly turn cold.

### 3. Subtitle Formatting & Readability Rules
- **Line limits:** Maximum **2 lines** per subtitle cue. Maximum **{max_chars} characters per line** (including spaces and punctuation).
- **Conciseness:** Tighten phrasing so viewers can read comfortably at normal speaking speed while keeping the punchline, subtext, and key details intact.
- **Line breaks:** Break lines at natural syntactic boundaries (never split a preposition from its noun, an auxiliary from a verb, or a name across two lines). Use ` | ` inside a single line output if you want to indicate an explicit line break, or normal spaces.
- **Dialogue dashes:** For two speakers in one cue, start each line with an en-dash and a space (`– `). For a single speaker, do not use a leading dash.
- **Tags & punctuation:** Preserve HTML/SRT formatting tags (`<i>`, `</i>`) and sound cues (`[зітхає]`, `[сміється]`) if present. Use proper Ukrainian typography (em-dashes `—` for pauses/apposition, guillemets `«»` for quotes if needed, proper apostrophe `'`).

### 4. Input / Output Protocol
- Input cues are formatted as `[ID] text` (where multiline cues use ` | `).
- Some cues are marked as `[CONTEXT - DO NOT OUTPUT]` to help you track speaker gender, `ти`/`ви`, and ongoing scenes.
- Translate **only** the target `[ID]` cues. Do not output any `[CONTEXT - DO NOT OUTPUT]` lines.
- Output **strictly** in the exact same `[ID] translated_text` format, preserving every ID in order. Do not add explanations, notes, or markdown code fences.

### 5. Film Brief
Use the brief as editorial guidance. Keep names, voices and deliberate echoes consistent across batches. Fit each expression to the current exchange. If a suggested translation conflicts with clear dialogue, follow the dialogue. Preserve the setup without revealing a later joke or twist. References marked № in the brief identify source cues. Output only the requested [ID] lines.

{film_brief}
"""

NO_BRIEF = "No extra brief provided. Infer speaker genders and ти/ви relationships carefully from dialogue context."

CONTEXT_HEADER = "### PREVIOUS CONTEXT (DO NOT TRANSLATE OR OUTPUT):"
CONTEXT_PREFIX = "[CONTEXT - DO NOT OUTPUT]"
TARGET_HEADER = "### TARGET CUES TO TRANSLATE:"

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

def _visible_len(s: str) -> int:
    return len(re.sub(r"<[^>]*>", "", s))


def _translation(cue: srtlib.Subtitle) -> Optional[str]:
    """Return the translation attached to a cue, if any (srt.Subtitle has no such field)."""
    return getattr(cue, "translated", None)


def _warn_overflow(cue_id, line_lengths, max_chars):
    print(f"Warning: cue {cue_id} does not fit within {max_chars} characters per line; keeping full text. Line lengths: {line_lengths}", file=sys.stderr)

def _split_words_preserving_tags(flat: str):
    words, i = [], 0
    while i < len(flat):
        if flat[i].isspace():
            i += 1
            continue
        start = i
        if flat[i] == "<":
            end = flat.find(">", i)
            i = len(flat) if end == -1 else end + 1
            while i < len(flat) and not flat[i].isspace():
                i += 1
        else:
            while i < len(flat) and not flat[i].isspace():
                i += 1
        words.append(flat[start:i])
    return words

SHORT_PREPOSITIONS = {"в", "у", "з", "із", "зі", "на", "до", "від", "за", "по",
                       "під", "над", "при", "про", "без", "для", "і", "й", "та",
                       "а", "але", "не", "ні", "що", "як"}

def wrap_subtitle_lines(text: str, max_chars: int = 42, max_lines: int = 2, cue_id=None) -> str:
    if max_chars <= 0:
        raise ValueError("--max-chars must be > 0")
    explicit_breaks = "\n" in text or " | " in text
    raw = text.replace(" | ", "\n")
    existing = [ln.strip() for ln in raw.split("\n") if ln.strip()]
    # Preserve explicit line breaks (e.g. speaker boundaries) even on overflow.
    if explicit_breaks and 0 < len(existing) <= max_lines:
        result = "\n".join(existing)
        _warn_if_overflow(result, max_chars, cue_id)
        return result
    flat = re.sub(r"\s+", " ", " ".join(existing)).strip()
    if _visible_len(flat) <= max_chars:
        return flat
    # Two-speaker split first if both sides fit
    speaker_split = re.split(r"\s+(?=[–—-]\s+)", flat, maxsplit=1)
    if len(speaker_split) == 2 and all(_visible_len(s) <= max_chars for s in speaker_split):
        return "\n".join(speaker_split)
    split = _best_two_line_split(_split_words_preserving_tags(flat), max_chars) if max_lines >= 2 else None
    result = f"{split[0]}\n{split[1]}" if split else flat
    _warn_if_overflow(result, max_chars, cue_id)
    return result

def _best_two_line_split(words, max_chars):
    best = None; best_score = float("inf")
    for i in range(1, len(words)):
        l1, l2 = " ".join(words[:i]), " ".join(words[i:])
        score = abs(_visible_len(l1) - _visible_len(l2))
        if _visible_len(l1) > max_chars: score += (_visible_len(l1) - max_chars) * 20
        if _visible_len(l2) > max_chars: score += (_visible_len(l2) - max_chars) * 20
        if words[i-1].lower().strip("«\"'") in SHORT_PREPOSITIONS: score += 15
        if score < best_score: best_score, best = score, (l1, l2)
    return best

def _warn_if_overflow(result: str, max_chars: int, cue_id):
    lengths = [_visible_len(ln) for ln in result.split("\n")]
    if any(n > max_chars for n in lengths):
        _warn_overflow(cue_id if cue_id is not None else "?", lengths, max_chars)

PROVIDER_KEYS = {"openrouter.ai": "OPENROUTER_API_KEY", "api.openai.com": "OPENAI_API_KEY"}

def resolve_api_key(explicit: Optional[str], base_url: str) -> Optional[str]:
    if explicit:
        return explicit
    host = httpx.URL(base_url).host or ""
    return os.getenv(PROVIDER_KEYS[host]) if host in PROVIDER_KEYS else None

@dataclass
class RunStats:
    model: str
    started: float = field(default_factory=time.monotonic)
    attempts: Dict[str, int] = field(default_factory=lambda: {"translation": 0})
    retries: int = 0
    usage: List[dict] = field(default_factory=list)
    total_cues: Optional[int] = None
    resumed: int = 0
    new: int = 0

    def summarize(self, status):
        hours, remainder = divmod(int(time.monotonic() - self.started), 3600)
        minutes, seconds = divmod(remainder, 60)
        elapsed = f"{hours:02}:{minutes:02}:{seconds:02}"
        total = sum(self.attempts.values())
        print(f"\n{status} · {elapsed} · {self.model}", file=sys.stderr)
        if self.total_cues is not None:
            print(f"Cues       {self.resumed + self.new}/{self.total_cues} complete · "
                  f"{self.new} new · {self.resumed} resumed", file=sys.stderr)
        retry_label = "retry" if self.retries == 1 else "retries"
        print(f"Requests   {total} translation · {self.retries} {retry_label}", file=sys.stderr)
        if not total:
            print("Tokens     0 input · 0 output · 0 total (no requests)", file=sys.stderr)
            print("Cost       0 credits (no requests)", file=sys.stderr)
            return
        tokens = [self.usage_total(key, label, total) for key, label in (
            ("prompt_tokens", "input"), ("completion_tokens", "output"), ("total_tokens", "total"))]
        if all(value.endswith(" unavailable") for value in tokens):
            tokens = ["unavailable"]
        print(f"Tokens     {' · '.join(tokens)}", file=sys.stderr)
        print(f"Cost       {self.usage_total('cost', 'credits', total)}", file=sys.stderr)

    def usage_total(self, key, label, total):
        values = [usage[key] for usage in self.usage if key in usage]
        if not values:
            return "unavailable" if key == "cost" else f"{label} unavailable"
        amount = sum(values)
        formatted = f"{amount:f}" if key == "cost" else f"{amount:,}"
        result = f"{formatted} {label}"
        if len(values) < total:
            result += f" (partial · {len(values)}/{total} requests reported)"
        return result


class VisibleContent:
    """Filter inline reasoning while holding back any split tag prefix."""

    def __init__(self):
        self.hidden = False
        self.pending = ""

    def feed(self, fragment):
        self.pending += fragment
        visible = []
        while self.pending:
            tag = "</think>" if self.hidden else "<think>"
            before, found, after = self.pending.partition(tag)
            if found:
                if not self.hidden:
                    visible.append(before)
                self.hidden = not self.hidden
                self.pending = after
                continue
            prefix_length = next((n for n in range(len(tag) - 1, 0, -1)
                                  if self.pending.endswith(tag[:n])), 0)
            end = len(self.pending) - prefix_length
            if not self.hidden:
                visible.append(self.pending[:end])
            self.pending = self.pending[end:]
            break
        return "".join(visible)

    def finish(self):
        return "" if self.hidden else self.pending


def _sse_events(lines):
    parts = []
    for number, raw_line in enumerate(lines):
        line = raw_line.decode("utf-8" if number else "utf-8-sig").rstrip("\r\n")
        if not line:
            if parts:
                yield "\n".join(parts)
                parts.clear()
        elif line.startswith("data:"):
            parts.append(line[5:].removeprefix(" "))
    if parts:
        yield "\n".join(parts)


def _read_stream(lines, record_usage, preview):
    content_filter = VisibleContent()
    fragments = []
    for event in _sse_events(lines):
        if not event.strip():
            continue
        if event.strip() == "[DONE]":
            tail = content_filter.finish()
            preview(tail)
            fragments.append(tail)
            return "".join(fragments).strip()
        data = json.loads(event, parse_float=Decimal)
        record_usage(data)
        choices = data.get("choices") or []
        if not choices:
            continue
        content = choices[0]["delta"].get("content")
        if content is not None:
            visible = content_filter.feed(content)
            fragments.append(visible)
            preview(visible)
    raise RuntimeError("Stream ended before [DONE].")


def _byte_lines(chunks):
    pending = b""
    for chunk in chunks:
        pending += chunk
        lines = pending.splitlines(keepends=True)
        if lines and not lines[-1].endswith((b"\n", b"\r")):
            pending = lines.pop()
        else:
            pending = b""
        yield from lines
    if pending:
        yield pending


def _read_response(response, stream, record_usage, preview):
    media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if stream and media_type == "text/event-stream":
        return _read_stream(_byte_lines(response.iter_raw()), record_usage, preview)

    body = response.read()
    data = json.loads(body, parse_float=Decimal)
    record_usage(data)
    content = _extract_content(data)
    if stream:
        preview(content)
    return content


def _extract_content(data):
    content = data["choices"][0]["message"]["content"]
    content_filter = VisibleContent()
    return (content_filter.feed(content) + content_filter.finish()).strip()

def call_chat_completion(endpoint: str, api_key: Optional[str], model: str, system_prompt: str, user_prompt: str, temperature: float = 0.25, disable_thinking: bool = True, timeout: int = 180, *, stream=False, stats=None, stage="translation", label=None, retry=False) -> str:
    host = httpx.URL(endpoint).host
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        "temperature": temperature,
    }
    if disable_thinking:
        payload.update(reasoning={"effort": "none"}, reasoning_effort="none")
    if stream:
        payload.update(stream=True, stream_options={"include_usage": True})
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if host == "openrouter.ai":
        headers.update({"HTTP-Referer": "https://localhost/srt-translator", "X-Title": "SRT Ukrainian Translator"})

    usage = {}
    preview_text = False

    def record_usage(data):
        reported = data.get("usage")
        if reported:
            usage.clear()
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if key in reported:
                    usage[key] = reported[key]
            if "cost" in reported:
                usage["cost"] = Decimal(reported["cost"])

    def preview(fragment):
        nonlocal preview_text
        if fragment:
            preview_text = True
            print(fragment, end="", flush=True)

    if label:
        print(label + (" · retry" if retry else ""), flush=True)
    if stats is not None:
        stats.attempts[stage] += 1
        stats.retries += int(retry)
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            with client.stream("POST", endpoint, content=json.dumps(payload).encode("utf-8"), headers=headers) as response:
                if response.status_code >= 400:
                    response.read()
                    response.raise_for_status()
                return _read_response(response, stream, record_usage, preview)
    finally:
        if stats is not None and usage:
            stats.usage.append(usage)
        if preview_text:
            print(flush=True)


BRACKET_CUE_RE = re.compile(r"^\[(\d+)\]\s*(.*)$")
LEGACY_CUE_RE = re.compile(r"^(\d+)\s+(.*)$")

def _parse_detailed(raw_output: str) -> Tuple[Dict[int, str], set]:
    text = raw_output.strip()
    if text.startswith("```"):
        lines = text.splitlines()[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines)
    results: Dict[int, str] = {}
    duplicates = set()
    current = None
    buffer = []
    in_bracketed = False

    def flush():
        nonlocal current, buffer
        if current is not None:
            value = " | ".join(buffer).strip()
            if current in results:
                duplicates.add(current)
            else:
                results[current] = value
        current = None
        buffer = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("```"):
            continue
        if line.startswith("###") or line.startswith("[CONTEXT"):
            flush()
            in_bracketed = False
            continue
        match = BRACKET_CUE_RE.match(line)
        if match:
            flush()
            current, in_bracketed = int(match.group(1)), True
            buffer = [match.group(2).strip()] if match.group(2).strip() else []
            continue
        match = LEGACY_CUE_RE.match(line)
        if match and not in_bracketed:
            flush()
            current, in_bracketed = int(match.group(1)), False
            buffer = [match.group(2).strip()] if match.group(2).strip() else []
            continue
        if current is not None:
            buffer.append(line)
    flush()
    return results, duplicates

def parse_model_output(raw_output: str) -> Dict[int, str]:
    return _parse_detailed(raw_output)[0]

def build_batch_prompt(context_cues: List[srtlib.Subtitle], target_cues: List[srtlib.Subtitle]) -> str:
    lines = []
    if context_cues:
        lines.append(CONTEXT_HEADER)
        for cue in context_cues:
            text = cue.content
            translated = _translation(cue)
            if translated:
                text += "  -->  " + translated
            lines.append(f"{CONTEXT_PREFIX} {_format_prompt_text(text)}")
        lines.append("")
    lines.append(TARGET_HEADER)
    for cue in target_cues:
        lines.append(f"[{cue.index}] {_format_prompt_text(cue.content)}")
    return "\n".join(lines)

def _write_srt(entries: List[srtlib.Subtitle], output_path: Path) -> None:
    output_path.write_text(srtlib.compose(entries, reindex=False).rstrip("\n") + "\n", encoding="utf-8")

def _wrapped_cue(cue: srtlib.Subtitle, content: str, max_chars: int) -> srtlib.Subtitle:
    return srtlib.Subtitle(cue.index, cue.start, cue.end, wrap_subtitle_lines(content, max_chars=max_chars, cue_id=cue.index))

def write_srt(cues: List[srtlib.Subtitle], output_path: Path, max_chars: int) -> None:
    _write_srt([_wrapped_cue(c, _translation(c), max_chars) for c in cues], output_path)

def write_dual_srt(cues: List[srtlib.Subtitle], output_path: Path, max_chars: int, source_color: Optional[str]=None) -> None:
    entries = []
    for c in cues:
        uk = wrap_subtitle_lines(_translation(c), max_chars=max_chars, cue_id=c.index)
        src = wrap_subtitle_lines(c.content, max_chars=max_chars, cue_id=c.index)
        if source_color:
            src = f'<font color="{source_color}">{src}</font>'
        entries.append(srtlib.Subtitle(c.index, c.start, c.end, f"{uk}\n{src}"))
    _write_srt(entries, output_path)

def _has_visible_text(value: str) -> bool:
    return bool(re.sub(r"<[^>]*>", "", value).replace("|", "").strip())


def _format_prompt_text(text: str) -> str:
    return text.replace("\n", " | ")

def _atomic_write_text(path: Path, content: str) -> None:
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Batch-translate .srt subtitles into natural Ukrainian.",
        epilog="Examples: python3 translate_srt.py movie.en.srt --stream; or "
               "python3 translate_srt.py movie.en.srt --brief movie.en.brief.txt --dual --stream. "
               "Prepare an editable brief with the subtitle-brief skill. "
               "The run summary goes to stderr. Usage marked partial covers only "
               "the requests that reported that statistic.",
    )
    parser.add_argument("input_srt", type=Path, help="Input .srt file to translate.")
    parser.add_argument("-o", "--output", type=Path, help="Ukrainian output path (or dual output with --dual-only).")
    parser.add_argument("--brief", type=Path, help="UTF-8 film brief file to include in the system prompt.")
    parser.add_argument("--stream", action="store_true", help="Preview translations live.")
    parser.add_argument("--dual", action="store_true", help="Also write a bilingual (Ukrainian + source) .dual.srt file.")
    parser.add_argument("--dual-only", action="store_true", help="Write only the bilingual file (to -o if given).")
    parser.add_argument("--dual-color", default=None, help="Hex color (#RRGGBB) for source lines in the dual file.")
    parser.add_argument("--batch-size", type=int, default=120, help="Cues per API request.")
    parser.add_argument("--overlap", type=int, default=18, help="Previous cues sent as context for each batch.")
    parser.add_argument("--max-chars", type=int, default=42, help="Maximum visible characters per output line.")
    parser.add_argument("--base-url", default=None, help="API base URL without a trailing slash (e.g. http://localhost:11434/v1).")
    parser.add_argument("--model", default=os.getenv("TRANSLATE_MODEL", "deepseek/deepseek-v4.1-flash-1214"), help="Model name.")
    parser.add_argument("--api-key", default=None, help="API key (overrides environment variables).")
    args = parser.parse_args(argv)
    stats = RunStats(args.model)
    status = "Failed"
    try:
        code = _run(args, stats)
        if code == 0:
            status = "Completed"
        return code
    except KeyboardInterrupt:
        status = "Interrupted"
        return 130
    finally:
        stats.summarize(status)


def _translate_batch(pending, context, batch_number, batch_count, args,
                     endpoint, api_key, system_prompt, stats, translations, checkpoint_path):
    """Translate one batch with up to three attempts; return the cues still unresolved."""
    for attempt in range(1, 4):
        label = (f"Batch {batch_number}/{batch_count} · cues "
                 f"{pending[0].index}–{pending[-1].index} · attempt {attempt}")
        raw = call_chat_completion(
            endpoint=endpoint, api_key=api_key, model=args.model, system_prompt=system_prompt,
            user_prompt=build_batch_prompt(context, pending), stream=args.stream,
            stats=stats, label=label, retry=attempt > 1,
        )
        parsed, duplicates = _parse_detailed(raw)
        unresolved = []
        for cue in pending:
            value = parsed.get(cue.index, "")
            if cue.index in duplicates or not _has_visible_text(value):
                unresolved.append(cue)
            else:
                cue.translated = value
                translations[str(cue.index)] = value
                stats.new += 1
        if len(unresolved) < len(pending):
            _atomic_write_text(checkpoint_path, json.dumps({"translations": translations}, ensure_ascii=False, indent=2))
        pending = unresolved
        if not pending:
            break
        if attempt < 3:
            time.sleep(1.5)
    return pending

def _run(args, stats):
    base_url = args.base_url or os.getenv("OPENAI_BASE_URL") or DEFAULT_BASE_URL
    endpoint = f"{base_url}/chat/completions"
    api_key = resolve_api_key(args.api_key, base_url)
    content = args.input_srt.read_text(encoding="utf-8-sig")
    cues = list(srtlib.parse(content, ignore_errors=True))
    stats.total_cues = len(cues)

    output_path = args.output or args.input_srt.with_suffix(".uk.srt")
    dual_path = output_path if args.dual_only and args.output else args.input_srt.with_suffix(".dual.srt")
    checkpoint_path = output_path.with_suffix(".progress.json")

    film_brief = args.brief.read_text(encoding="utf-8").strip() if args.brief else NO_BRIEF

    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(film_brief=film_brief, max_chars=args.max_chars)
    translations = {}
    if checkpoint_path.exists():
        saved = json.loads(checkpoint_path.read_text(encoding="utf-8"))["translations"]
        for cue in cues:
            cue.translated = saved.get(str(cue.index))
            if cue.translated:
                translations[str(cue.index)] = cue.translated
        stats.resumed = len(translations)
        print(f"Resumed {stats.resumed}/{len(cues)} cues from {checkpoint_path.name}")

    total = len(cues)
    batch_count = (total + args.batch_size - 1) // args.batch_size
    for batch_number, start in enumerate(range(0, total, args.batch_size), 1):
        batch = cues[start:start + args.batch_size]
        pending = [cue for cue in batch if not _translation(cue)]
        if not pending:
            continue
        context = cues[max(0, start - args.overlap):start]
        pending = _translate_batch(pending, context, batch_number, batch_count, args,
                                   endpoint, api_key, system_prompt, stats,
                                   translations, checkpoint_path)
        complete = len(translations)
        print(f"Validated {complete}/{total} cues ({complete / total:.0%})", flush=True)
        if pending:
            ids = ", ".join(str(cue.index) for cue in pending)
            print(f"Unresolved cue IDs after 3 attempts: {ids}", file=sys.stderr)
            return 1

    if not args.dual_only:
        write_srt(cues, output_path, max_chars=args.max_chars)
        print(f"Saved Ukrainian subtitles to: {output_path}")
    if args.dual or args.dual_only:
        write_dual_srt(cues, dual_path, max_chars=args.max_chars, source_color=args.dual_color)
        print(f"Saved dual-language subtitles to: {dual_path}")
    checkpoint_path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
