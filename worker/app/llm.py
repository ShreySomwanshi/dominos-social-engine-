import json
import os
import urllib.request


def is_llm_configured() -> bool:
    """Return True when either a cloud API key or a custom local GPU LLM_BASE_URL is configured."""
    if os.getenv("MOCK_MODE", "true").lower() == "true":
        return False
    return bool(os.getenv("OPENAI_API_KEY", "").strip() or os.getenv("LLM_BASE_URL", "").strip())


def chat_json(prompt: str) -> tuple[dict, int, str]:
    """Call OpenAI or an OpenAI-compatible local GPU server (vLLM / Ollama) returning JSON."""
    base_url = (os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("LLM_MODEL") or "gpt-4o"
    api_key = os.getenv("OPENAI_API_KEY", "").strip() or "local-gpu"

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
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    tokens = int(data.get("usage", {}).get("total_tokens", 0))
    parsed = json.loads(data["choices"][0]["message"]["content"])
    provider = "local_gpu_llm" if os.getenv("LLM_BASE_URL", "").strip() else "openai"
    return parsed, tokens, provider
