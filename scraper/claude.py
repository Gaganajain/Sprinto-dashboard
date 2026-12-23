"""Claude writes the emails and handles the replies. If it cannot answer, Gemini does, so a demo never stops."""
import json

import anthropic

from .extract import Gemini, GeminiError

MODEL = "claude-opus-5-6"
ONE_TOOL = ("Answer by calling exactly one of the tools. Never answer in plain text: "
            "nobody reads it. If nothing is left to do, call finish_turn.")


def plain_schema(schema):
    """The schemas in this app are written for Gemini (OBJECT, STRING). Claude wants standard JSON Schema."""
    if isinstance(schema, dict):
        made = {k: v.lower() if k == "type" and isinstance(v, str) else plain_schema(v) for k, v in schema.items()}
        return {**made, "additionalProperties": False} if made.get("type") == "object" else made
    return [plain_schema(x) for x in schema] if isinstance(schema, list) else schema


class Claude:
    def __init__(self, key, model="", backup=None, log=print, client=None):
        self.model, self.backup, self.log = model or MODEL, backup, log
        self.note = lambda model, tokens_in, tokens_out: None       # costs.track replaces this to count the tokens
        self.client = client or anthropic.Anthropic(api_key=key, timeout=30.0, max_retries=1)

    def ask(self, prompt, schema, **options):
        """An answer in the shape of the schema. options are Gemini's own (tries, temperature) and only reach the backup."""
        def call():
            r = self._create(prompt, output_config={"effort": "low", "format": {"type": "json_schema", "schema": plain_schema(schema)}})
            if r.stop_reason != "end_turn":
                raise GeminiError(f"stopped early: {r.stop_reason}")
            return json.loads("".join(b.text for b in r.content if b.type == "text"))
        return self._or_backup(call, lambda: self.backup.ask(prompt, schema, **options))

    def choose(self, prompt, tools, **options):
        """Claude picks one of the tools and says what to give it: returns (name, arguments)."""
        def call():
            made = [{"name": t["name"], "description": t["description"], "strict": True,
                     "input_schema": plain_schema(t.get("parameters") or {"type": "OBJECT", "properties": {}})} for t in tools]
            r = self._create(prompt, system=ONE_TOOL, tools=made, output_config={"effort": "low"},
                             tool_choice={"type": "auto", "disable_parallel_tool_use": True})
            picked = [b for b in r.content if b.type == "tool_use"]
            if r.stop_reason != "tool_use" or len(picked) != 1:
                raise GeminiError(f"no action chosen ({r.stop_reason})")
            return picked[0].name, dict(picked[0].input)
        return self._or_backup(call, lambda: self.backup.choose(prompt, tools, **options))

    def embed(self, text):
        if not self.backup:
            raise GeminiError("no embedding model")
        return self.backup.embed(text)

    def _create(self, prompt, **options):
        r = self.client.messages.create(model=self.model, max_tokens=8000, messages=[{"role": "user", "content": prompt}], **options)
        self.note(self.model, r.usage.input_tokens, r.usage.output_tokens)      # thinking is inside output_tokens
        return r

    def _or_backup(self, call, backup):
        try:
            return call()
        except anthropic.AuthenticationError:
            why = "the ANTHROPIC_API_KEY was not accepted"
        except anthropic.RateLimitError:
            why = "HTTP 429 limit reached"
        except anthropic.APIStatusError as e:
            why = f"HTTP {e.status_code} {e.message}"[:200]
        except anthropic.APIConnectionError as e:       # also a timeout
            why = type(e).__name__
        except (GeminiError, ValueError) as e:
            why = str(e)[:200]
        if not self.backup:
            raise GeminiError(why)
        self.log(f"Claude did not answer ({why}); Gemini answered instead")
        return backup()


def writer(env, gemini_model="", log=print):
    """The model that writes: Claude if its key is set, with Gemini behind it. Otherwise Gemini alone, or None."""
    gemini = Gemini(env["GEMINI_API_KEY"], gemini_model) if env.get("GEMINI_API_KEY") else None
    return Claude(env["ANTHROPIC_API_KEY"], env.get("CLAUDE_MODEL"), gemini, log) if env.get("ANTHROPIC_API_KEY") else gemini
