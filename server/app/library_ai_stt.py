"""Soniox transcription worker entrypoint.

Runs in a child process so the SDK can clear proxy environment variables
without affecting the library server.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _segments(tokens: list[object]) -> list[dict[str, object]]:
    segments: list[dict[str, object]] = []
    buf: list[str] = []
    start: int | None = None
    end: int | None = None
    speaker: str | None = None
    language: str | None = None

    def flush() -> None:
        nonlocal buf, start, end, speaker, language
        text = "".join(buf).strip()
        if text and start is not None:
            segments.append(
                {
                    "text": text,
                    "startMs": int(start),
                    "endMs": int(end if end is not None else start),
                    "speaker": speaker,
                    "language": language,
                }
            )
        buf, start, end, speaker, language = [], None, None, None, None

    for token in tokens:
        text = str(getattr(token, "text", "") or "")
        raw_speaker = getattr(token, "speaker", None)
        raw_language = getattr(token, "language", None)
        token_speaker = None if raw_speaker is None else str(raw_speaker)
        token_language = raw_language if isinstance(raw_language, str) and raw_language else None
        token_start = int(getattr(token, "start_ms", None) or 0)
        token_end = getattr(token, "end_ms", None)
        token_end = token_start if token_end is None else int(token_end)
        if start is None:
            start, end, speaker, language = token_start, token_end, token_speaker, token_language
            buf = [text]
            continue
        gap = token_start - int(end or start)
        speaker_changed = token_speaker != speaker and token_speaker is not None and speaker is not None
        if speaker_changed or token_end - start > 8000 or gap > 1500:
            flush()
            start, end, speaker, language = token_start, token_end, token_speaker, token_language
            buf = [text]
        else:
            buf.append(text)
            end = token_end
            if language is None:
                language = token_language
    flush()
    return segments


def main() -> int:
    for key in (
        "http_proxy",
        "https_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
        "no_proxy",
        "NO_PROXY",
    ):
        os.environ.pop(key, None)
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        api_key = str(payload.get("apiKey") or "")
        audio_path = Path(str(payload.get("audioPath") or ""))
        if not api_key:
            raise RuntimeError("缺少 Soniox API key")
        if not audio_path.is_file():
            raise RuntimeError("音频文件不存在")
        from soniox import SonioxClient
        from soniox.types import CreateTranscriptionConfig, StructuredContext

        context = str(payload.get("context") or "").strip()
        config = CreateTranscriptionConfig(
            model=str(payload.get("model") or "stt-async-preview"),
            language_hints=list(payload.get("languageHints") or ["zh", "en"]),
            enable_speaker_diarization=True,
            enable_language_identification=True,
            context=StructuredContext(text=context) if context else None,
        )
        # httpx also reads the macOS system proxy via urllib even after the
        # proxy environment variables are removed. Soniox uploads are large;
        # force a direct connection so an interactive proxy cannot stall them.
        client = SonioxClient(api_key=api_key, timeout_sec=300, trust_env=False)
        with audio_path.open("rb") as handle:
            result = client.stt.transcribe_and_wait_with_tokens(
                file=handle,
                filename=audio_path.name,
                config=config,
                delete_after=True,
                wait_interval_sec=2,
                wait_timeout_sec=int(payload.get("maxWaitSeconds") or 7200),
            )
        segments = _segments(list(getattr(result, "tokens", None) or []))
        text = str(getattr(result, "text", "") or "")
        if not segments and text.strip():
            segments = [{"text": text.strip(), "startMs": 0, "endMs": 0, "speaker": None, "language": None}]
        json.dump({"text": text, "segments": segments}, sys.stdout, ensure_ascii=False)
        return 0
    except Exception as exc:  # noqa: BLE001 - child process boundary
        sys.stderr.write(str(exc)[:500])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
