# SRT Ukrainian Translator

Batch-translate `.srt` subtitles into natural Ukrainian using an OpenAI-compatible
chat-completions API. SRT parsing and serialization use the
[`srt`](https://pypi.org/project/srt/) package, and HTTP requests use
[`httpx`](https://www.python-httpx.org/).

The translator is a self-contained [uv](https://docs.astral.sh/uv/) script: the
prompts, SRT handling, and HTTP client all live in `translate_srt.py`, and its
PEP 723 header declares the `srt` and `httpx` dependencies. Install `uv` and run
it directly; uv resolves the dependencies automatically:

```bash
uv run translate_srt.py movie.en.srt --stream
```

This supervised proof of concept expects a well-formed UTF-8 SRT, valid
settings, and distinct paths for the source, brief, outputs, and checkpoint.
Timecodes are parsed into `srt` timestamps and normalized when written back.

## Workflows

Translation without a brief is a single command:

```bash
uv run translate_srt.py movie.en.srt --stream
```

To use an editorial brief, ask an agent to prepare one from the full source SRT
with the [subtitle-brief skill](.agents/skills/subtitle-brief/SKILL.md), review
the saved Ukrainian brief, then pass its actual path to the translator:

```bash
uv run translate_srt.py movie.en.srt --brief movie.en.brief.txt --stream --dual
```

The skill carries the editorial instructions for voices, forms of address,
recurring jokes and contextual terminology. The CLI neither invokes the skill
nor writes a brief. `--brief FILE` is read once as UTF-8 and included in the
system prompt for every batch and retry; a missing file is an error. Without
the flag the translator uses its no-brief guidance and ignores nearby brief
files.

For a local Ollama model:

```bash
uv run translate_srt.py movie.en.srt \
  --base-url http://localhost:11434/v1 \
  --model qwen3.8:27b \
  --batch-size 80 \
  --brief movie.en.brief.txt \
  --dual
```

## Live preview and run summary

```bash
uv run translate_srt.py movie.en.srt --brief movie.en.brief.txt --dual --stream
```

`--stream` previews translations as they arrive. The CLI labels each batch
and retry and shows how many cues have passed validation. If a stream fails,
any text it already displayed is provisional. The next attempt starts fresh,
and the checkpoint retains previously validated cues.

Every run reports its status, elapsed time, model, cue counts, and the number
of translation requests and retries on stderr. Token counts and costs come
from the provider. A line such as `0.0123 credits (partial · 1/3 requests
reported)` is the subtotal from the requests that supplied a cost. Each
statistic can have different coverage. `unavailable` means no request
supplied that statistic, and `no requests` means no API calls were made during
this run. Resumed translations do not add to usage.

## Provider configuration

- Set `--base-url` or `OPENAI_BASE_URL` to an API base such as
  `http://localhost:11434/v1`, without a trailing slash or
  `/chat/completions`. The CLI appends `/chat/completions`. The default
  base is `https://openrouter.ai/api/v1`.
- `--api-key` takes precedence over the provider environment variable.
  Use `OPENROUTER_API_KEY` for `openrouter.ai` and `OPENAI_API_KEY` for
  `api.openai.com`. Other hosts use a key only if passed explicitly.
- Timeouts, HTTP 429, and 5xx responses are retried with increasing delays.
  HTTP 401 and 403 fail immediately. A provider that rejects the reasoning
  or streaming usage options is retried with the rejected option omitted.

## Editing prompts

Edit `SYSTEM_PROMPT_TEMPLATE` inside `translate_srt.py` to change the
translation instructions, including how the brief is applied. Keep
`{film_brief}` and `{max_chars}` in the template.

To try a revised brief, save it under a new path, review it, and translate to
a separate output file so the previous translation and checkpoint stay
intact:

```bash
uv run translate_srt.py movie.en.srt --brief movie.v2.brief.txt -o movie.v2.uk.srt
```

## Incomplete translations

A translation is complete only when every input cue has a validated model
response with the matching ID. Missing, duplicated, or empty translations
are retried (up to 3 attempts per batch, only for the unresolved cues).
If cues remain unresolved, the unresolved IDs are listed on stderr, the
exit status is nonzero, no final SRT files are created or overwritten,
and the checkpoint is retained. There is no fallback to source text.

## Checkpoint recovery

Validated cues are saved atomically to `<output>.progress.json` whenever
a request adds translations. A rerun reads those cues and requests only the
remaining ones. Reuse a checkpoint with the same input, model, endpoint,
and brief. Move the checkpoint aside before starting a fresh translation
with different inputs or settings. The CLI removes the checkpoint after
writing all requested subtitle files.

## Running the tests

```bash
uv run python -B -m unittest discover -s tests
uv run translate_srt.py --help
```

The suite uses `unittest`/`unittest.mock`/`tempfile` with mocked HTTP —
no network access, API keys, or Ollama required.
