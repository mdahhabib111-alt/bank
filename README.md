# Night Watch
Fraud rule engine: `GET /health`, `POST /decide`.

## Run
    pip install -r requirements.txt
    export LLM_URL=...      # any OpenAI-compatible chat completions URL
    export LLM_API_KEY=...  # never commit this
    export LLM_MODEL=...    # a fast model
    uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1

## Test
    python replay.py Night_Watch_Night_0.json
    (restart the server before each replay)

## Deploy
Any host with HTTPS that does not sleep. Start command as above (use the host's port).
State is in memory: one worker, and no restart or redeploy during evaluation.

## Assumption
When several rules match, the strictest decision wins (`engine.combine`).
