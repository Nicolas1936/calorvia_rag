"""API HTTP du RAG : `uv run calorvia-api`, documentation interactive sur http://127.0.0.1:8010/docs."""
from calorvia_rag.config import settings, runner_settings
from calorvia_rag.qdrant import get_qdrant_client, get_current_collection_name
from calorvia_rag.embedding import get_embedder
from calorvia_rag.rag.ask import generate_response, get_llm_client, cited_passages

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from qdrant_client.http.exceptions import ApiException

from contextlib import asynccontextmanager
from time import perf_counter
from urllib.parse import quote

import asyncio
import logging
import openai
import requests
import uvicorn

logger = logging.getLogger('uvicorn.error')


# --- 1. Le format des requêtes et des réponses ---

class AskRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace = True)

    question: str = Field(min_length = 3, max_length = 1000, examples = ['Quand le nouvel ERP démarre-t-il ?'])

class Source(BaseModel):
    number: int                  # le [n] de la réponse
    document: str
    page: int | None             # à partir de 1
    date: str | None
    url: str

class AskResponse(BaseModel):
    answer: str
    sources: list[Source]        # seulement les passages cités
    passages_read: int
    seconds: float
    config: str

class Health(BaseModel):
    status: str
    config: str
    collection: str
    points: int


# --- 2. Le démarrage et l'arrêt ---

@asynccontextmanager
async def lifespan(app):
    """Les clients sont créés une fois au démarrage et partagés par toutes les requêtes."""
    app.state.qdrant_client = get_qdrant_client()
    app.state.embedder = get_embedder()
    app.state.semaphore = asyncio.Semaphore(settings.llm_parallel_requests)     # les slots de llama.cpp, comme le runner
    async with get_llm_client() as llm_client:
        app.state.llm_client = llm_client
        yield
    app.state.embedder.close()
    app.state.qdrant_client.close()

app = FastAPI(title = 'Calorvia RAG', version = '1.0.0', lifespan = lifespan)


# --- 3. Les erreurs des services ---

async def service_error(request, exc):
    """Qdrant, l'embedder, le reranker ou le LLM ne répond pas, ou répond par une erreur : 502, le détail va dans le journal."""
    logger.error('%s %s : %s: %s', request.method, request.url.path, type(exc).__name__, exc)
    return JSONResponse(status_code = 502, content = {'detail': f'Un service du RAG est indisponible ({type(exc).__name__}).'})

for error in (openai.APIError, requests.RequestException, ApiException):
    app.add_exception_handler(error, service_error)


# --- 4. Les routes ---

def to_source(number, payload, base_url):
    page = payload['page'] + 1 if payload.get('page') is not None else None     # à partir de 0 dans le payload
    url = f"{base_url}files/{quote(payload['document'])}"
    return Source(
        number = number,
        document = payload['document'],
        page = page,
        date = payload.get('doc_date'),
        url = f'{url}#page={page}' if page else url,
    )

@app.post('/ask')
async def ask(body: AskRequest, request: Request) -> AskResponse:
    """Répond à une question, avec les sources citées."""
    state = request.app.state
    async with state.semaphore:
        begin = perf_counter()
        answer, _, chunks = await generate_response(body.question, state.qdrant_client, state.embedder, state.llm_client)
        seconds = perf_counter() - begin

    return AskResponse(
        answer = answer,
        sources = [to_source(n, payload, request.base_url) for n, payload in cited_passages(answer, chunks)],
        passages_read = len(chunks),
        seconds = round(seconds, 2),
        config = runner_settings['name'],
    )

@app.get('/health')
def health(request: Request) -> Health:
    """La collection de la configuration courante existe et n'est pas vide."""
    qdrant_client = request.app.state.qdrant_client
    collection = get_current_collection_name()
    points = qdrant_client.count(collection).count if qdrant_client.collection_exists(collection) else 0
    if points == 0:
        raise HTTPException(503, f'Collection Qdrant {collection} absente ou vide.')
    return Health(status = 'ok', config = runner_settings['name'], collection = collection, points = points)

@app.get('/files/{path:path}')
def get_file(path: str) -> FileResponse:
    """Un document du corpus, pour ouvrir une source. Un chemin qui sort du corpus est refusé."""
    root = settings.corpus_folder.resolve()
    file = (root / path).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        raise HTTPException(404, 'Document introuvable.')
    return FileResponse(file)


def main():
    uvicorn.run(app, host = settings.api_host, port = settings.api_port)


if __name__ == '__main__':
    main()