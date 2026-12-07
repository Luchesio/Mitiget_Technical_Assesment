"""Advisory AI assistant for auditors.

Design rules (worth saying out loud in a GRC context):

* **Advisory only** – the assistant returns suggestions; it never creates, edits or
  transitions anything. A human has to act through the normal, permission-checked API.
* **Traceable** – every call is stored in ``AIInteraction`` (who asked, which model,
  prompt version, a digest of the exact prompt, the output, and whether we fell back).
* **Validated** – model output is parsed and validated against a schema; dates are
  computed by the server, never trusted from the model.
* **Resilient** – with no API key, a timeout, or malformed output, a deterministic
  rule-based assistant answers instead, so the demo and the product never hard-fail.
* **Provider-agnostic** – any OpenAI-compatible endpoint (OpenAI, Groq, Gemini, Ollama...).
"""
