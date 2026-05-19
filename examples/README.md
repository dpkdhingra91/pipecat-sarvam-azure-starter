# Examples

Drop-in JSON configs for `POST /connect`. Each file represents one bot persona × language combination.

| File | Persona | Language | What it does |
|---|---|---|---|
| [`hindi-tutor.json`](hindi-tutor.json) | tutor | Hindi | Conversational Hindi practice — corrects gently by modeling correct phrasing, never switches to English |
| [`english-support.json`](english-support.json) | support | Indian English | SaaS customer-support agent for a fictional analytics company |
| [`tamil-journal.json`](tamil-journal.json) | journal | Tamil | Voice journal companion — listens warmly, gentle follow-ups, no advice |

## Run one

With the server running on `:7860`:

```bash
# Send the connect request
curl -s -X POST http://localhost:7860/connect \
  -H 'Content-Type: application/json' \
  -d @examples/hindi-tutor.json | jq

# Returns: { "ws_url": "/ws?sid=<hex>" }
# Open that WS path from the browser client at http://localhost:7860/
# or drive it programmatically with voice-agent-qa.
```

## Add your own

Copy any file in this folder and edit the JSON. The only required fields are:

- `bot_persona` — `tutor` / `support` / `journal` / `default`
- `language_code` — `en`, `hi`, `ta`, `te`, `kn`, `ml`, `bn`, `gu`, `mr`, `pa`, or `or`

Everything else is persona-specific and passed through to the system-prompt builder. See [`server/system_prompts.py`](../server/system_prompts.py) for what each persona reads.

## Roll your own persona

1. Add a new function to `server/system_prompts.py`:
   ```python
   def my_persona_prompt(ctx: dict) -> str:
       return f"You are ..."
   ```
2. Register it in `PROMPT_BUILDERS`:
   ```python
   PROMPT_BUILDERS["mypersona"] = my_persona_prompt
   ```
3. Use `"bot_persona": "mypersona"` in your connect body.
