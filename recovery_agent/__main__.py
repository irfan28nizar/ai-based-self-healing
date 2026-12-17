"""Run with:  ADMIN_TOKEN=<token> .venv/bin/python -m recovery_agent

Listens on 127.0.0.1:8009 by default (AGENT_HOST, AGENT_PORT)."""
import os

import uvicorn

from recovery_agent.app import create_app

if __name__ == "__main__":
    uvicorn.run(create_app(), host=os.getenv("AGENT_HOST", "127.0.0.1"), port=int(os.getenv("AGENT_PORT", "8009")))
