"""
LLM abstraction – supports OpenAI, Claude (Anthropic), Gemini.
Reads LLM_PROVIDER from env (default: openai).
"""
import os
import json
import re
from typing import Any

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "openai").lower()

SYSTEM_PROMPT = """You are an expert email copywriter.
Given a context (purpose, tone, sender name/signature, call-to-action) and a row of contact data,
write a highly personalised email.

RULES:
- Use {{Name}} placeholder where the contact name appears (it will be substituted).
- Keep subject under 60 characters.
- Body should be 100-200 words, professional, warm, and action-oriented.
- Return a ready-to-send email with a natural greeting, short paragraphs, and the sender signature.
- Use the contact data as the source of truth for the recipient's name, role, and company; names in the campaign instruction are examples only.
- Never include internal labels such as "Purpose:", "Tone:", "Sender/Signature:", or "Call-to-Action:" in the email body.
- Respond ONLY with valid JSON: {"subject": "...", "body": "..."}
"""

def _build_user_msg(context: str, row: dict[str, Any]) -> str:
    row_clean = {k: v for k, v in row.items() if not k.startswith("_")}
    purpose = _context_value(context, "Purpose")
    tone = _context_value(context, "Tone", "Professional yet warm")
    sender = _context_value(context, "Sender/Signature")
    cta = _context_value(context, "Call-to-Action")
    return f"""Use the campaign instruction below to write the final email. The instruction is guidance, not email text: never quote, copy, or expose it in the subject or body.

Campaign instruction:
{purpose}

Tone: {tone}
Sender signature: {sender}
Call to action: {cta}

Contact data (personalise from these values): {json.dumps(row_clean, default=str)}

Return only the ready-to-send personalised email as JSON."""


def _context_value(context: str, label: str, fallback: str = "") -> str:
    """Read one context field without leaking the prompt into the email body."""
    prefix = f"{label.lower()}:"
    for line in context.splitlines():
        if line.strip().lower().startswith(prefix):
            return line.split(":", 1)[1].strip()
    return fallback


def _contact_name(row: dict[str, Any]) -> str:
    name = row.get("Name") or row.get("name") or row.get("Full Name") or row.get("full_name")
    if name and str(name).strip():
        return str(name).strip()

    email = str(row.get("Email") or row.get("email") or "").strip()
    local_part = email.split("@", 1)[0]
    words = re.sub(r"[._-]+", " ", local_part).split()
    return " ".join(word.capitalize() for word in words) if words else "there"


def _instruction_contact(purpose: str) -> tuple[str, str, str]:
    """Extract optional contact details from an instruction when the row lacks them."""
    match = re.search(
        r"\bto\s+([^,\.]+),\s*([^,\.]+?)\s+at\s+([^\.\(]+)",
        purpose or "",
        re.IGNORECASE,
    )
    if not match:
        return "", "", ""
    return tuple(part.strip() for part in match.groups())


def _has_internal_context(text: str) -> bool:
    """Detect a provider response that accidentally exposes our internal prompt."""
    return bool(re.search(r"(?i)(?:^|\n)\s*(?:purpose|tone|sender(?:/| )signature|call-to-action)\s*:", text or ""))


def _fallback_email(context: str, row: dict[str, Any]) -> tuple[str, str]:
    """Produce a useful, human-looking draft when no LLM provider is available."""
    purpose = _context_value(context, "Purpose")
    instruction_name, instruction_role, instruction_company = _instruction_contact(purpose)
    recipient = _contact_name(row)
    if recipient == "there" and instruction_name:
        recipient = instruction_name
    first_name = recipient.split()[0] if recipient != "there" else "there"
    company = str(row.get("Company") or row.get("company") or instruction_company).strip()
    role = str(row.get("Role") or row.get("role") or row.get("Title") or instruction_role).strip()

    sender = _context_value(context, "Sender/Signature", "Manoj Rajendran")
    sender_name = sender.split(",", 1)[0].strip() or "Manoj Rajendran"
    sender_first_name = sender_name.split()[0]
    cta = _context_value(context, "Call-to-Action", "Would you be open to a quick 15-minute discussion this week?")
    if not cta or len(cta) < 10:
        cta = "Would you be open to a quick 15-minute discussion this week?"

    finance_instruction = bool(re.search(r"(?i)finance|invoice|payment|reconciliation|workflow automation", purpose or ""))
    if company and finance_instruction:
        subject = f"Simplifying Finance Operations at {company}"
        opening = f"I wanted to reach out to explore how {company} manages finance operations, particularly invoice processing, payment tracking, and reconciliation."
    elif finance_instruction:
        subject = "Simplifying Finance Operations"
        opening = "I wanted to reach out to explore how your team manages finance operations, particularly invoice processing, payment tracking, and reconciliation."
    else:
        subject = f"A quick idea for {company}" if company else "A quick idea for your team"
        audience = role or "your team"
        opening = f"I wanted to share a quick idea that could help {company or 'your team'} and {audience.lower()} work more efficiently."

    body = (
        f"Hi {first_name},\n\n"
        f"{opening}\n\n"
        "At Credang AI & Data Solutions, we help businesses automate repetitive workflows using AI, "
        "helping finance teams reduce manual effort and improve operational efficiency.\n\n"
        "I'd love to understand your current processes and explore whether automation could add value to your team.\n\n"
        f"{cta}\n\n"
        f"Best regards,\n{sender_first_name}\nCredang AI & Data Solutions"
    )
    return subject, body

# ── OpenAI ───────────────────────────────────────────────────────────────────
async def _openai(context: str, row: dict) -> tuple[str, str]:
    from openai import AsyncOpenAI
    client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    resp = await client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": _build_user_msg(context, row)},
        ],
        response_format={"type": "json_object"},
        temperature=0.7,
    )
    data = json.loads(resp.choices[0].message.content)
    return data["subject"], data["body"]

# ── Claude ───────────────────────────────────────────────────────────────────
async def _claude(context: str, row: dict) -> tuple[str, str]:
    import anthropic
    client = anthropic.AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
    msg = await client.messages.create(
        model="claude-3-haiku-20240307",
        max_tokens=512,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": _build_user_msg(context, row)}],
    )
    data = json.loads(msg.content[0].text)
    return data["subject"], data["body"]

# ── Gemini ───────────────────────────────────────────────────────────────────
async def _gemini(context: str, row: dict) -> tuple[str, str]:
    import google.generativeai as genai
    genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
    model_name = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")
    model = genai.GenerativeModel(model_name, system_instruction=SYSTEM_PROMPT)
    resp = await model.generate_content_async(
        _build_user_msg(context, row),
        generation_config=genai.types.GenerationConfig(
            response_mime_type="application/json",
            temperature=0.7,
        ),
    )
    data = json.loads(resp.text)
    return data["subject"], data["body"]

# ── Dispatcher ───────────────────────────────────────────────────────────────
async def generate_email(context: str, row: dict[str, Any]) -> tuple[str, str]:
    try:
        if LLM_PROVIDER == "claude":
            subject, body = await _claude(context, row)
        elif LLM_PROVIDER == "gemini":
            subject, body = await _gemini(context, row)
        else:
            subject, body = await _openai(context, row)
        if _has_internal_context(subject) or _has_internal_context(body):
            return _fallback_email(context, row)
        return subject.strip(), body.strip()
    except Exception as e:
        # Graceful fallback – keep the draft natural even when an LLM key is missing.
        return _fallback_email(context, row)

