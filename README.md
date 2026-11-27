# BR Tech Deals Affiliate API

Microsserviço em **Python 3.11 + FastAPI** containerizado em Docker para coletar ofertas de tecnologia e hardware no Brasil (SSDs, GPUs, memórias, periféricos, monitores e notebooks), filtrar promoções reais usando **Ollama (`qwen2.5:7b`)** rodando localmente na mesma VPS, converter links de afiliado e expor uma API pronta para consumo por um **n8n externo** postar no Telegram.

---

## Arquitetura

```text
Fontes Públicas (RSS / JSON APIs)
        │
        ▼  httpx (async + headers realistas) + BeautifulSoup + feedparser
  Coletores Modulares (app/collectors/)
        │
        ▼  Deduplicação 72h (permite reentrada se preço cair >= 5%)
  Conversor de Afiliados (app/services/affiliate.py)
        │  - Remove UTMs / tags de terceiros
        │  - Amazon BR -> ?tag={AMAZON_AFFILIATE_TAG}
        │  - Hooks prontos para Mercado Livre e Shopee
        ▼
  Filtro LLM Local (app/services/ollama_filter.py -> http://ollama:11434)
        │  - JSON estrito com qwen2.5:7b
        │  - is_tech_hardware=false ou hype_score < 6 -> status="rejected"
        │  - Aprovadas -> status="pending"
        ▼
  SQLite com WAL ativado (app/database.py + app/models.py)
        │
        ▼  REST API protegida por X-API-Key (porta 8001)
  n8n externo ──► Telegram
```

### Estrutura do Projeto

```text
.
├── app/
│   ├── main.py                     # Endpoints FastAPI e ciclo de vida
│   ├── config.py                   # Configurações tipadas via .env (pydantic-settings)
│   ├── database.py                 # Engine SQLAlchemy + SQLite WAL PRAGMAs
│   ├── models.py                   # Tabela `offers` e enum `OfferStatus`
│   ├── schemas.py                  # Contratos Pydantic (requests, responses e Ollama JSON)
│   ├── security.py                 # Validação constant-time do header X-API-Key
│   ├── logging_config.py           # Logs estruturados em JSON
│   ├── collectors/
│   │   ├── base.py                 # Interface BaseCollector, RawOffer, parser de preço/cupom
│   │   ├── rss_collector.py        # Coletor assíncrono de feeds RSS/Atom
│   │   ├── json_api_collector.py   # Coletor genérico de APIs JSON públicas
│   │   └── registry.py             # Carregador de sources.json + RSS_FEEDS
│   └── services/
│       ├── affiliate.py            # Limpeza de URL, hash determinístico, Amazon/ML/Shopee
│       ├── ollama_filter.py        # Cliente assíncrono do Ollama com validação estrita
│       └── pipeline.py             # Orquestração, isolamento de falhas e regra das 72h / -5%
├── tests/                          # Testes unitários e de integração (pytest)
├── sources.json                    # Fontes configuráveis de coleta (RSS e JSON API)
├── Dockerfile                      # Imagem enxuta python:3.11-slim (usuário não-root)
├── docker-compose.yml              # Serviços `deals-api` (8001) + `ollama` (11434)
├── requirements.txt
└── .env.example
```

---

## Deploy na VPS Linux (Ubuntu 8 vCPUs / 32GB RAM / sem GPU)

### 1. Configurar variáveis de ambiente

```bash
cp .env.example .env
# Gere uma chave de API forte:
openssl rand -hex 32
```

Edite o arquivo `.env` e defina pelo menos:
- `API_KEY`: chave gerada acima (será usada no n8n no header `X-API-Key`).
- `AMAZON_AFFILIATE_TAG`: sua tag de associado da Amazon Brasil (ex.: `meucanaltech-20`).

### 2. Subir os containers

```bash
docker compose up -d --build
```

### 3. Baixar o modelo `qwen2.5:7b` no Ollama (primeira execução)

```bash
docker exec -it ollama ollama pull qwen2.5:7b
```

> **Dica de performance (sem GPU):** Em uma VPS com 8 vCPUs e 32GB de RAM, o `qwen2.5:7b` quantizado ocupa ~4.7GB de RAM e processa cada oferta em alguns segundos. O `docker-compose.yml` e o `.env.example` já vêm ajustados com `OLLAMA_NUM_PARALLEL=1` e `OLLAMA_CONCURRENCY=1` para evitar disputa de CPU.

### 4. Configurar fontes em `sources.json` (ou `.env`)

- Edite `sources.json` para habilitar/desabilitar feeds RSS ou cadastrar endpoints JSON públicos (com suporte a `items_path` e `mapping` em dot-notation).
- Você também pode adicionar feeds RSS rapidamente via `.env` usando `RSS_FEEDS=https://feed1.xml,https://feed2.xml`.
- O `sources.json` é montado como volume read-only no container (`./sources.json:/app/sources.json:ro`) e lido dinamicamente a cada `POST /scrape/run`, sem precisar rebuildar a imagem.

---

## Testando os Endpoints (`curl`)

Defina suas variáveis no shell para facilitar os testes:

```bash
export API_URL="http://localhost:8001"
export API_KEY="troque-por-uma-chave-secreta-bem-forte"
```

### 1. Healthcheck (`GET /health`)

Verifica saúde da API, conectividade e modo `WAL` do SQLite, e status do Ollama + disponibilidade do modelo `qwen2.5:7b`:

```bash
curl -s "${API_URL}/health" | jq .
```

Exemplo de resposta:
```json
{
  "status": "ok",
  "timestamp": "2026-11-26T21:00:00Z",
  "database": {
    "ok": true,
    "detail": "Database reachable",
    "journal_mode": "wal",
    "model": null,
    "model_available": null
  },
  "ollama": {
    "ok": true,
    "detail": "Ollama reachable and model available",
    "journal_mode": null,
    "model": "qwen2.5:7b",
    "model_available": true
  }
}
```

### 2. Disparar Coleta e Filtro (`POST /scrape/run`)

Executa coletores + conversão de afiliados + curadoria via Ollama em background (`BackgroundTasks`):

```bash
curl -s -X POST "${API_URL}/scrape/run" \
  -H "X-API-Key: ${API_KEY}" | jq .
```

Exemplo de resposta (`202 Accepted`):
```json
{
  "status": "accepted",
  "run_id": "a1b2c3d4e5f6",
  "sources_triggered": 1,
  "sources": ["hardmob_promocoes_rss"],
  "message": "Coleta iniciada em background para 1 fonte(s)."
}
```

### 3. Buscar Ofertas Pendentes (`GET /offers/pending?limit=5`)

Retorna ofertas com `status="pending"` ordenadas por maior `hype_score` e mais recentes:

```bash
curl -s "${API_URL}/offers/pending?limit=5" \
  -H "X-API-Key: ${API_KEY}" | jq .
```

### 4. Marcar Oferta como Postada (`POST /offers/{offer_id}/mark-posted`)

Atualiza o `status` para `"posted"` e grava o timestamp UTC em `posted_at`:

```bash
curl -s -X POST "${API_URL}/offers/1/mark-posted" \
  -H "X-API-Key: ${API_KEY}" | jq .
```

---

## Fluxo Recomendado no n8n

1. **Workflow de Coleta (Schedule Trigger a cada 15–30 min):**
   - HTTP Request `POST http://<IP_VPS>:8001/scrape/run` com header `X-API-Key`.
2. **Workflow de Postagem no Telegram (Schedule Trigger a cada 10–15 min):**
   - HTTP Request `GET http://<IP_VPS>:8001/offers/pending?limit=3` com header `X-API-Key`.
   - Split Out em `offers`.
   - Nó Telegram envia `title`, `price`, `old_price`, `coupon`, `category`, `hype_score` e `affiliate_url` (com `image_url`).
   - HTTP Request `POST http://<IP_VPS>:8001/offers/{{ $json.id }}/mark-posted` com header `X-API-Key`.

---

## Adicionando Novos Coletores ou Programas de Afiliados

- **Novo Coletor:** crie uma subclasse de `BaseCollector` em `app/collectors/`, implemente `async def collect(self, client: httpx.AsyncClient) -> list[RawOffer]` e registre o `type` em `COLLECTOR_REGISTRY` (`app/collectors/registry.py`).
- **Mercado Livre / Shopee:** as funções `convert_mercadolivre` e `convert_shopee` em `app/services/affiliate.py` já estão roteadas por domínio e documentadas com os passos exatos de integração.

---

## Testes Automatizados

Execute os testes localmente ou via container Docker sem precisar instalar Python na máquina:

```bash
docker run --rm -v "$(pwd):/app" -w /app python:3.11-slim \
  sh -c "pip install -q -r requirements-dev.txt && pytest -v"
```
