# Manual UI verification

Before reporting a manual UI update as complete:

1. Run the project's syntax or build check (e.g. `python -m py_compile app.py` in the UI's environment).
2. Confirm the source contains the direct `machine run` path and no temp protocol creation, `puda protocol run`, or custom direct-NATS dispatch.
3. Confirm the UI runs its CLI calls in a PUDA project directory (one with `puda.config`); otherwise Start and Home fail with `run this inside a PUDA project`.
4. Confirm the UI process is running and its local health or root endpoint returns HTTP 200.
5. Only provide a shared (e.g. Tailnet) URL after that URL also succeeds.
