import asyncio
import base64
import io
import json
import os
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path


def is_llm_configured() -> bool:
    """Return True when any live LLM key (Gemini, OpenAI, Groq) or local GPU LLM_BASE_URL is set."""
    return bool(
        os.getenv("GEMINI_API_KEY", "").strip()
        or os.getenv("OPENAI_API_KEY", "").strip()
        or os.getenv("GROQ_API_KEY", "").strip()
        or os.getenv("LLM_BASE_URL", "").strip()
    )


def _post_chat_completion(base_url: str, api_key: str, model: str, prompt: str) -> dict:
    """Send one OpenAI-compatible JSON chat completion request."""
    body = json.dumps(
        {
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": "Return valid JSON only."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.4,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "DominosSocialEngine/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=75) as resp:
        return json.loads(resp.read().decode("utf-8"))


def chat_json_with_model(prompt: str) -> tuple[dict, int, str, str]:
    """Call Gemini, OpenAI, local GPU, or Groq (and auto-fallback to Groq) and return (parsed_json, tokens, provider, model_used)."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    custom_url = os.getenv("LLM_BASE_URL", "").strip()
    env_model = os.getenv("LLM_MODEL", "").strip()
    groq_model = os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-120b"

    attempts: list[tuple[str, str, str, list[str]]] = []
    if custom_url:
        attempts.append((
            "local_gpu_llm",
            custom_url.rstrip("/"),
            openai_key or gemini_key or "local-gpu",
            [env_model or "gpt-4o"],
        ))
    elif gemini_key:
        primary = env_model if env_model.startswith("gemini") else "gemini-2.5-flash"
        candidates = [
            primary,
            "gemini-2.5-flash",
            "gemini-2.5-flash-lite",
            "gemini-3.8-flash",
            "gemini-3.5-flash-lite",
        ]
        attempts.append((
            "gemini",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            gemini_key,
            list(dict.fromkeys(candidates)),
        ))
    elif openai_key:
        attempts.append((
            "openai",
            "https://api.openai.com/v1",
            openai_key,
            [env_model or "gpt-4o"],
        ))

    if groq_key:
        groq_models = list(dict.fromkeys([
            groq_model,
            "openai/gpt-oss-120b",
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-20b",
            "llama-3.3-70b-versatile",
        ]))
        attempts.append((
            "groq",
            "https://api.groq.com/openai/v1",
            groq_key,
            groq_models,
        ))

    if not attempts:
        raise RuntimeError("No LLM API key or LLM_BASE_URL configured.")

    data = None
    last_err = None
    used_provider = attempts[0][0]
    used_model = attempts[0][3][0]

    for prov, base_url, api_key, models in attempts:
        for idx, model in enumerate(models):
            try:
                data = _post_chat_completion(base_url, api_key, model, prompt)
                used_provider = prov
                used_model = model
                break
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                last_err = RuntimeError(f"{prov} HTTP {exc.code} for model '{model}': {err_body}")
                if exc.code in (429, 503):
                    time.sleep(1.0)
                if idx < len(models) - 1:
                    continue
                print(f"[LLM] Provider '{prov}' exhausted ({last_err}); trying fallback if available.")
            except (TimeoutError, urllib.error.URLError) as exc:
                last_err = RuntimeError(f"{prov} timeout/network error for model '{model}': {exc}")
                if idx < len(models) - 1:
                    time.sleep(1.0)
                    continue
                print(f"[LLM] Provider '{prov}' unreachable ({last_err}); trying fallback if available.")
        if data is not None:
            break

    if data is None:
        raise last_err or RuntimeError("LLM call failed")

    tokens = int(data.get("usage", {}).get("total_tokens", 0))
    content = (data["choices"][0]["message"].get("content") or "").strip()
    if content.startswith("```"):
        content = content.strip("`")
        if content.startswith("json"):
            content = content[4:].strip()
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        start = content.find("{")
        end = content.rfind("}")
        if start != -1 and end > start:
            parsed = json.loads(content[start : end + 1])
        else:
            raise
    print(f"[LLM] {used_provider} model={used_model} tokens={tokens}")
    return parsed, tokens, used_provider, used_model


def chat_json(prompt: str) -> tuple[dict, int, str]:
    """Call Gemini (free tier), OpenAI, or local GPU server with retry on transient 429/503."""
    parsed, tokens, provider, _ = chat_json_with_model(prompt)
    return parsed, tokens, provider


def synthesize_gemini_tts(text: str, language: str, out_wav: Path) -> bool:
    """Synthesize speech using Gemini 3.8 Flash TTS into a 24kHz WAV file. Returns True on success."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_key or not text.strip():
        return False

    voice_map = {"en": "Kore", "fr": "Aoede", "de": "Puck"}
    voice_name = voice_map.get(language.lower(), "Kore")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash-tts:generateContent?key={gemini_key}"

    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": text.strip()}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name}
                    }
                },
            },
        }
    ).encode("utf-8")

    data = None
    for attempt in range(2):
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503) and attempt == 0:
                time.sleep(2)
                continue
            return False
        except Exception:
            return False

    try:
        inline = data["candidates"][0]["content"]["parts"][0]["inlineData"]
        audio_bytes = base64.b64decode(inline["data"])
        mime = (inline.get("mimeType") or "").lower()
    except Exception:
        return False

    if "wav" in mime and audio_bytes[:4] == b"RIFF":
        out_wav.write_bytes(audio_bytes)
        return True

    # Gemini TTS typically returns raw 16-bit signed little-endian PCM at 24000 Hz
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(audio_bytes)
    return True


def synthesize_local_tts(text: str, language: str, out_wav: Path) -> bool:
    """Synthesize speech using a local GPU TTS endpoint (LOCAL_TTS_URL) when configured."""
    tts_url = os.getenv("LOCAL_TTS_URL", "").strip()
    if not tts_url or not text.strip():
        return False

    payload = json.dumps({"text": text.strip(), "language": language.lower()}).encode("utf-8")
    req = urllib.request.Request(
        tts_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            audio_bytes = resp.read()
        if len(audio_bytes) > 512:
            out_wav.write_bytes(audio_bytes)
            return True
    except Exception as exc:
        print(f"[Local TTS] unavailable: {exc}")
    return False


def synthesize_edge_tts(text: str, language: str, out_mp3: Path) -> bool:
    """Synthesize free Swiss-localized neural speech via edge-tts (no API key needed)."""
    if not text.strip():
        return False
    try:
        import edge_tts
    except ImportError:
        return False

    voice_map = {
        "de": "de-CH-LeniNeural",
        "fr": "fr-CH-ArianeNeural",
        "en": "en-GB-SoniaNeural",
    }
    voice = voice_map.get(language.lower(), "en-GB-SoniaNeural")

    async def _run() -> None:
        communicate = edge_tts.Communicate(text.strip(), voice)
        await communicate.save(str(out_mp3))

    try:
        asyncio.run(_run())
        return out_mp3.exists() and out_mp3.stat().st_size > 512
    except Exception as exc:
        print(f"[edge-tts] synthesis failed: {exc}")
        return False


def synthesize_elevenlabs_tts(text: str, language: str, out_mp3: Path) -> bool:
    """Synthesize speech using ElevenLabs Multilingual v2 API when ELEVENLABS_API_KEY is configured."""
    api_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not api_key or not text.strip():
        return False

    # Default pre-made ElevenLabs voice IDs (override via ELEVENLABS_VOICE_ID if desired)
    voice_id = os.getenv("ELEVENLABS_VOICE_ID", "").strip() or "21m00Tcm4TlvDq8ikWAM"
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    payload = json.dumps(
        {
            "text": text.strip(),
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {"stability": 0.45, "similarity_boost": 0.75},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "xi-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            audio_bytes = resp.read()
        if len(audio_bytes) > 512:
            out_mp3.write_bytes(audio_bytes)
            return True
    except Exception as exc:
        print(f"[ElevenLabs] synthesis failed, falling back: {exc}")
    return False


def _prepare_tts_text(text: str, language: str) -> str:
    """Format CHF prices cleanly in the target spoken language so TTS never reads '.90' as English 'ninety'."""
    import re

    out = text.strip()
    lang = (language or "en").lower()

    def _fmt_chf(m: re.Match) -> str:
        euros, cents = m.group(1), m.group(2)
        if lang == "fr":
            return f"{euros} francs" if cents == "00" else f"{euros} francs {cents}"
        if lang == "de":
            return f"{euros} Franken" if cents == "00" else f"{euros} Franken {cents}"
        return f"{euros}.{cents} Swiss francs"

    out = re.sub(r"\bCHF\s*(\d+)[.,](\d{2})\b", _fmt_chf, out, flags=re.IGNORECASE)
    out = re.sub(r"\b(\d+)[.,](\d{2})\s*CHF\b", _fmt_chf, out, flags=re.IGNORECASE)
    return out


def synthesize_voiceover(text: str, language: str, out_dir: Path) -> tuple[Path | None, str]:
    """Generate voiceover audio using the best configured/free/local provider available."""
    if not text.strip():
        return None, "none"

    spoken_text = _prepare_tts_text(text, language)

    local_wav = out_dir / "voiceover_local.wav"
    if synthesize_local_tts(spoken_text, language, local_wav):
        return local_wav, "local_gpu_tts"

    el_mp3 = out_dir / "voiceover_elevenlabs.mp3"
    if synthesize_elevenlabs_tts(spoken_text, language, el_mp3):
        return el_mp3, "elevenlabs"

    edge_mp3 = out_dir / "voiceover_edge.mp3"
    if synthesize_edge_tts(spoken_text, language, edge_mp3):
        return edge_mp3, "edge_tts"

    gemini_wav = out_dir / "voiceover_gemini.wav"
    if synthesize_gemini_tts(spoken_text, language, gemini_wav):
        return gemini_wav, "gemini_tts"

    return None, "none"


def generate_food_image(prompt: str, out_path: Path) -> bool:
    """Generate a Domino's-style appetizing food photo via Gemini Image API if available on key."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_key or not prompt.strip():
        return False

    models = ["gemini-2.5-flash-image", "gemini-2.0-flash-exp-image-generation"]
    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt.strip()}]}],
            "generationConfig": {"responseModalities": ["IMAGE"]},
        }
    ).encode("utf-8")

    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parts = data["candidates"][0]["content"]["parts"]
            for part in parts:
                inline = part.get("inlineData") or part.get("inline_data")
                if inline and inline.get("data"):
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(base64.b64decode(inline["data"]))
                    return True
        except Exception as exc:
            print(f"[Gemini Image] {model} unavailable: {exc}")
            continue
    return False
