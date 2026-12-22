"""
llm_provider.py — umschaltbarer LLM-Anbieter für alle Serbo-Bots (serbo_core).

LLM_PROVIDER wählt, wohin chat()/chat_stream()/embed() gehen:

  litellm  Atolls-LiteLLM-Proxy (LITELLM_BASE_URL/_API_KEY) — seit 21.12.2026 abgeschaltet
  airia    Airia AI Gateway (AIRIA_BASE_URL/_API_KEY), OpenAI-Format auf drei Pfaden:
             gemini-*  → /vertex/v1      (Google Vertex; Embeddings nativ per :embedContent)
             claude-*  → /anthropic/v1
             sonst     → /openai/v1
  local    beliebiger OpenAI-kompatibler Server (LOCAL_LLM_BASE_URL, z. B. Ollama …/v1)

Aufrufer bleiben unverändert: sie nennen ein Modell (meist einen Alias aus der config) und
schicken einen OpenAI-Payload; `prepare()` liefert URL, Header und den an den Anbieter
angepassten Payload.
"""
from __future__ import annotations

import re

from serbo_core import config as C

PROVIDERS = ("litellm", "airia", "local")

# LiteLLM-Aliase → Namen, die Airia kennt (Präfixe weg, Punkt-Versionen).
_AIRIA_ALIASES = {
    "gemini-3-1-pro-preview": "gemini-3.1-pro-preview",
    "gemini-3-5-flash": "gemini-3.5-flash",
}
# Gemini 3 auf Airia: Budgets bis hier ohne Denken, darüber „low“ + Reserve fürs Denken.
_TINY_BUDGET = 300
_THINK_HEADROOM = 1024
_PREFIX_RX = re.compile(r"^(?:vertex_ai|gemini|google|openai|anthropic|azure)/", re.I)


def provider() -> str:
    p = (C.LLM_PROVIDER or "litellm").strip().lower()
    return p if p in PROVIDERS else "litellm"


def is_configured() -> bool:
    p = provider()
    if p == "airia":
        return bool(C.AIRIA_BASE_URL and C.AIRIA_API_KEY)
    if p == "local":
        return bool(C.LOCAL_LLM_BASE_URL)
    return bool(C.LITELLM_BASE_URL and C.LITELLM_API_KEY)


def model_name(model: str) -> str:
    """Modellname so, wie ihn der aktive Anbieter erwartet."""
    if provider() != "airia":
        return model
    m = _PREFIX_RX.sub("", model or "")
    return _AIRIA_ALIASES.get(m, m)


def _family(model: str) -> str:
    m = model_name(model).lower()
    if m.startswith(("gemini", "gemma")):
        return "gemini"
    if m.startswith("claude"):
        return "claude"
    return "openai"


def base_url(model: str = "") -> str:
    p = provider()
    if p == "airia":
        root = C.AIRIA_BASE_URL.rstrip("/")
        return {"gemini": f"{root}/vertex/v1", "claude": f"{root}/anthropic/v1"}.get(
            _family(model), f"{root}/openai/v1")
    if p == "local":
        return C.LOCAL_LLM_BASE_URL.rstrip("/")
    return C.LITELLM_BASE_URL.rstrip("/")


def headers() -> dict:
    p = provider()
    key = {"airia": C.AIRIA_API_KEY, "local": C.LOCAL_LLM_API_KEY}.get(p, C.LITELLM_API_KEY)
    h = {"Content-Type": "application/json"}
    if key:
        h["Authorization"] = f"Bearer {key}"
    return h


def chat_url(model: str) -> str:
    return f"{base_url(model)}/chat/completions"


def adapt(payload: dict) -> dict:
    """OpenAI-Payload an den aktiven Anbieter anpassen (gibt eine Kopie zurück)."""
    if provider() != "airia":
        return dict(payload)
    out = dict(payload)
    model = out.get("model", "")
    out["model"] = model_name(model)
    fam = _family(model)
    tools = list(out.get("tools") or [])
    if any("googleSearch" in t or "google_search" in t for t in tools):
        # LiteLLM reichte googleSearch an Gemini durch; Airia/Vertex nimmt nur web_search_options.
        tools = [t for t in tools if "googleSearch" not in t and "google_search" not in t]
        out["web_search_options"] = {}
    if tools:
        out["tools"] = tools
    else:
        out.pop("tools", None)
    if fam == "claude":
        out.pop("temperature", None)        # Claude 5.x auf Airia lehnt temperature ab (400)
    if fam == "gemini" and out["model"].startswith("gemini-3"):
        # Gemini 3.x kennt kein „none“ (denkt trotzdem); „minimal“ schaltet das Denken ab.
        # Das Denken zählt in max_tokens: ohne Vorgabe frisst es kleine Budgets komplett
        # (Injection-Guard mit 5 Tokens → leere Antwort → Fehlalarm).
        eff = out.get("reasoning_effort")
        mt = out.get("max_tokens") or 0
        if eff == "none" or (eff is None and mt and mt <= _TINY_BUDGET):
            out["reasoning_effort"] = "minimal"
        elif eff is None:
            out["reasoning_effort"] = "low"
            if mt:
                out["max_tokens"] = mt + _THINK_HEADROOM
    return out


def prepare(payload: dict) -> tuple[str, dict, dict]:
    """→ (url, headers, payload) für einen chat/completions-Call."""
    p = adapt(payload)
    return chat_url(payload.get("model", "")), headers(), p


# ── Embeddings ───────────────────────────────────────────────────────────────
def embed_request(model: str, text: str) -> tuple[str, dict, dict]:
    """→ (url, headers, body) für ein Embedding."""
    if provider() == "airia" and _family(model) == "gemini":
        # Vertex bietet Gemini-Embeddings nur nativ an (OpenAI-/embeddings → 404).
        return (f"{C.AIRIA_BASE_URL.rstrip('/')}/vertex/v1/models/{model_name(model)}:embedContent",
                headers(), {"content": {"parts": [{"text": text}]}})
    return f"{base_url(model)}/embeddings", headers(), {"model": model_name(model), "input": text}


def embed_vector(data: dict) -> list[float] | None:
    """Vektor aus der Antwort ziehen (OpenAI- oder Vertex-Form)."""
    try:
        if "embedding" in data:
            return list(data["embedding"]["values"])
        return data["data"][0]["embedding"]
    except (KeyError, IndexError, TypeError):
        return None


def describe() -> str:
    """Kurzbeschreibung für Health-Check/Logs (ohne Schlüssel)."""
    p = provider()
    return f"{p} ({base_url() if p != 'airia' else C.AIRIA_BASE_URL})"
