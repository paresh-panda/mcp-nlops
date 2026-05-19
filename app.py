"""
app.py — FastAPI app: MCP Client + Ollama bridge + UI server

Architecture:
    Browser  →  /api/ask  →  MCP Client  →  MCP Server (port 8001, SSE)
                                ↕                   ↕
                             Ollama            K8s + Prometheus tools
                          (decides which
                           tools to call)

Run AFTER mcp_server.py is up:
    uvicorn app:app --reload --port 8765
"""

import os, json, asyncio
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import StreamingResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from mcp import ClientSession
from mcp.client.sse import sse_client

# ── Config ────────────────────────────────────────────────────────────────────
MCP_SERVER_URL = os.getenv("MCP_SERVER_URL", "http://localhost:8001/sse")
OLLAMA_URL     = os.getenv("OLLAMA_URL",     "http://localhost:11434")
OLLAMA_MODEL   = os.getenv("OLLAMA_MODEL",   "llama3.1")   # needs tool-calling support

app = FastAPI(title="MCP NL Ops")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# ── System prompt ─────────────────────────────────────────────────────────────
SYSTEM_PROMPT = """You are an expert Kubernetes and MLOps operations assistant.
You have tools available to query the live cluster. Always call the right tools
before answering — never guess from memory.

Rules:
- Lead with the direct answer.
- Name specific pod/deployment/metric names, not generalities.
- If you see a problem (restart, drift, crash), say so and suggest a concrete fix.
- If a metric is None/null, say it is unavailable — do not invent values.
- Keep answers tight: 3-6 sentences or a short list. Plain text only."""


# ── MCP ↔ Ollama tool format converter ────────────────────────────────────────

def mcp_tool_to_ollama(tool) -> dict:
    """
    Convert an MCP Tool object to Ollama's function-calling format.
    MCP: { name, description, inputSchema: { type, properties, required } }
    Ollama: { type: "function", function: { name, description, parameters } }
    """
    return {
        "type": "function",
        "function": {
            "name":        tool.name,
            "description": tool.description or "",
            "parameters":  tool.inputSchema if tool.inputSchema else {"type": "object", "properties": {}},
        },
    }


# ── Core MCP + Ollama agentic loop ────────────────────────────────────────────

async def run_mcp_ollama(question: str):
    """
    Generator that yields SSE events through the full MCP ↔ Ollama loop:

    1. Connect to MCP server, discover tools (list_tools)
    2. Send question + tools to Ollama (non-streaming, gets tool_call decisions)
    3. For each tool Ollama wants to call: call_tool via MCP
    4. Feed results back to Ollama for final synthesis (streaming)
    5. Yield events: tools_discovered, tool_calling, tool_result, token, done
    """

    def emit(payload: dict) -> str:
        return f"data: {json.dumps(payload)}\n\n"

    async with sse_client(MCP_SERVER_URL) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # ── Step 1: Discover available tools from MCP server ──────────────
            tools_result = await session.list_tools()
            mcp_tools    = tools_result.tools
            ollama_tools = [mcp_tool_to_ollama(t) for t in mcp_tools]

            yield emit({
                "type":  "tools_discovered",
                "tools": [t.name for t in mcp_tools],
                "count": len(mcp_tools),
            })

            # ── Step 2: First Ollama call — tool selection ────────────────────
            # Ollama looks at the question + tool schemas and decides what to call.
            # This replaces the old keyword router — the LLM reasons about it.
            messages = [
                {"role": "system",  "content": SYSTEM_PROMPT},
                {"role": "user",    "content": question},
            ]

            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(f"{OLLAMA_URL}/api/chat", json={
                    "model":   OLLAMA_MODEL,
                    "stream":  False,
                    "tools":   ollama_tools,
                    "messages": messages,
                    "options": {"temperature": 0.1},
                })
                first_response = resp.json()

            assistant_msg = first_response.get("message", {})
            tool_calls    = assistant_msg.get("tool_calls") or []

            # ── Step 3: Execute each tool call via MCP ────────────────────────
            messages.append({"role": "assistant", "content": None, "tool_calls": tool_calls})

            for call in tool_calls:
                fn        = call.get("function", {})
                tool_name = fn.get("name", "")
                tool_args = fn.get("arguments", {})
                if isinstance(tool_args, str):
                    try:
                        tool_args = json.loads(tool_args)
                    except:
                        tool_args = {}

                yield emit({
                    "type": "tool_calling",
                    "tool": tool_name,
                    "args": tool_args,
                })

                # MCP call — JSON-RPC to the server
                try:
                    mcp_result = await session.call_tool(tool_name, tool_args)
                    # MCP returns a list of content blocks
                    result_text = "\n".join(
                        block.text if hasattr(block, "text") else json.dumps(block, default=str)
                        for block in mcp_result.content
                    )
                except Exception as e:
                    result_text = f"Tool error: {e}"

                yield emit({
                    "type":   "tool_result",
                    "tool":   tool_name,
                    "result": result_text[:400],   # preview for UI
                })

                # Append tool result to conversation
                messages.append({
                    "role":    "tool",
                    "content": result_text,
                })

            # ── Step 4: Final Ollama call — synthesise + stream ───────────────
            yield emit({"type": "synthesising"})

            async with httpx.AsyncClient(timeout=90.0) as client:
                async with client.stream("POST", f"{OLLAMA_URL}/api/chat", json={
                    "model":    OLLAMA_MODEL,
                    "stream":   True,
                    "messages": messages,
                    "options":  {"temperature": 0.1, "num_predict": 512},
                }) as stream_resp:
                    async for line in stream_resp.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            chunk = json.loads(line)
                            token = chunk.get("message", {}).get("content", "")
                            if token:
                                yield emit({"type": "token", "content": token})
                        except:
                            pass

            yield emit({"type": "done"})


# ── API ───────────────────────────────────────────────────────────────────────

class AskRequest(BaseModel):
    question: str

@app.post("/api/ask")
async def ask(req: AskRequest):
    async def generate():
        try:
            async for event in run_mcp_ollama(req.question.strip()):
                yield event
                await asyncio.sleep(0)
        except Exception as e:
            msg = str(e)
            if "TaskGroup" in msg or "ConnectError" in msg or "ConnectionRefused" in msg.replace(" ",""):
                msg = "Ollama is not reachable. Check that the ollama pod is Running and the model has finished loading."
            yield f"data: {json.dumps({'type': 'error', 'message': msg})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@app.get("/api/health")
async def health():
    """Check MCP server reachability and Ollama availability."""
    mcp_ok = ollama_ok = False
    mcp_tools = []

    try:
        async with sse_client(MCP_SERVER_URL) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                result    = await s.list_tools()
                mcp_tools = [t.name for t in result.tools]
                mcp_ok    = True
    except:
        pass

    try:
        async with httpx.AsyncClient(timeout=5) as c:
            resp = await c.get(f"{OLLAMA_URL}/api/tags")
            ollama_ok = resp.status_code == 200
    except:
        pass

    return {
        "mcp_server":  "ok" if mcp_ok  else "unreachable",
        "ollama":      "ok" if ollama_ok else "unreachable",
        "model":       OLLAMA_MODEL,
        "mcp_tools":   mcp_tools,
        "tool_count":  len(mcp_tools),
    }

@app.get("/api/suggest")
def suggest():
    return [
        "What is the current state of my cluster?",
        "Are any pods crashing or restarting?",
        "How is the drift detection model performing?",
        "Which deployments don't have all replicas ready?",
        "Are there any Kubernetes warning events?",
        "What is the Redis stream consumer lag?",
        "Are there any anomalous metrics in the last 30 minutes?",
        "How much memory and CPU is the namespace consuming?",
    ]

@app.get("/")
def index():
    return HTMLResponse(Path("frontend/index.html").read_text())
