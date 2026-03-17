import logging
import os
import sys
from contextlib import asynccontextmanager
from typing import Optional

import redis.asyncio as redis
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.middleware.cors import CORSMiddleware

from agent.clients.dial_client import DialClient
from agent.clients.http_mcp_client import HttpMCPClient
from agent.clients.stdio_mcp_client import StdioMCPClient
from agent.conversation_manager import ConversationManager
from agent.models.message import Message

# Configure logging
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger(__name__)

conversation_manager: Optional[ConversationManager] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize MCP clients, Redis, and ConversationManager on startup"""
    global conversation_manager

    logger.info("Application startup initiated")

    tools = []
    tool_name_client_map = {}

    ums_client = await HttpMCPClient.create("http://localhost:8005/mcp")
    ums_tools = await ums_client.get_tools()
    for tool in ums_tools:
        tools.append(tool)
        tool_name_client_map[tool["function"]["name"]] = ums_client
    logger.info("UMS MCP: %d tools loaded", len(ums_tools))

    fetch_client = await HttpMCPClient.create("https://remote.mcpservers.org/fetch/mcp")
    fetch_tools = await fetch_client.get_tools()
    for tool in fetch_tools:
        tools.append(tool)
        tool_name_client_map[tool["function"]["name"]] = fetch_client
    logger.info("Fetch MCP: %d tools loaded", len(fetch_tools))

    ddg_client = await StdioMCPClient.create("mcp/duckduckgo:latest")
    ddg_tools = await ddg_client.get_tools()
    for tool in ddg_tools:
        tools.append(tool)
        tool_name_client_map[tool["function"]["name"]] = ddg_client
    logger.info("DuckDuckGo MCP: %d tools loaded", len(ddg_tools))

    dial_api_key = os.getenv("DIAL_API_KEY")
    if not dial_api_key:
        raise ValueError("DIAL_API_KEY environment variable is required")

    dial_client = DialClient(
        api_key=dial_api_key,
        endpoint="https://ai-proxy.lab.epam.com",
        model="gpt-4o",
        tools=tools,
        tool_name_client_map=tool_name_client_map,
    )
    logger.info("DIAL Client initialized with %d tools", len(tools))

    redis_client = redis.Redis(host="localhost", port=6379, decode_responses=True)
    await redis_client.ping()
    logger.info("Redis connected")

    conversation_manager = ConversationManager(dial_client, redis_client)
    logger.info("Application startup complete")

    yield

    await redis_client.aclose()
    logger.info("Application shutdown complete")


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Request/Response Models
class ChatRequest(BaseModel):
    message: Message
    stream: bool = True


class ChatResponse(BaseModel):
    content: str
    conversation_id: str


class ConversationSummary(BaseModel):
    id: str
    title: str
    created_at: str
    updated_at: str
    message_count: int


class CreateConversationRequest(BaseModel):
    title: Optional[str] = None


# Endpoints
@app.get("/health")
async def health():
    """Health check endpoint"""
    logger.debug("Health check requested")
    return {
        "status": "healthy",
        "conversation_manager_initialized": conversation_manager is not None
    }


@app.post("/conversations")
async def create_conversation(request: CreateConversationRequest):
    """Create a new conversation"""
    title = request.title or "New Conversation"
    conversation = await conversation_manager.create_conversation(title)
    return conversation


@app.get("/conversations", response_model=list[ConversationSummary])
async def list_conversations():
    """List all conversations"""
    return await conversation_manager.list_conversations()


@app.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: str):
    """Get a specific conversation"""
    conversation = await conversation_manager.get_conversation(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation


@app.delete("/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str):
    """Delete a conversation"""
    deleted = await conversation_manager.delete_conversation(conversation_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"message": "Conversation deleted successfully"}


@app.post("/conversations/{conversation_id}/chat")
async def chat(conversation_id: str, request: ChatRequest):
    """Chat endpoint with streaming and non-streaming support"""
    try:
        result = await conversation_manager.chat(
            request.message,
            conversation_id,
            stream=request.stream,
        )

        if request.stream:
            return StreamingResponse(result, media_type="text/event-stream")
        else:
            return ChatResponse(**result)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error("Chat error: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn
    logger.info("Starting UMS Agent server")
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8011,
        log_level="debug",
    )