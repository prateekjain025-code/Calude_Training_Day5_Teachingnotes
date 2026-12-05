PY ?= python3

install:
	$(PY) -m pip install -r requirements.txt

run:            ## real LLM via OpenRouter (needs OPENROUTER_API_KEY in .env)
	$(PY) -m uvicorn app.api:app --host 0.0.0.0 --port 8000

demo:           ## offline mock-LLM mode, no API key needed
	LLM_MOCK=1 $(PY) -m uvicorn app.api:app --host 0.0.0.0 --port 8000

test:
	LLM_MOCK=1 $(PY) -m pytest -q
