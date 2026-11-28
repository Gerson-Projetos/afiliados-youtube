# BR Tech Deals Affiliate API

Microsserviço em **Python 3.11 + FastAPI** containerizado em Docker para coletar ofertas de tecnologia e hardware no Brasil (SSDs, GPUs, memórias, periféricos, monitores e notebooks), filtrar promoções reais usando a **API do Google Gemini (`google-genai`, padrão `gemini-2.5-flash`)**, converter links de afiliado e expor uma API pronta para consumo pelo **n8n local** (via rede Docker compartilhada) postar no Telegram.

O projeto foi otimizado para rodar 100% em um **servidor local Ubuntu** (Notebook Ryzen 5 2500U, 12GB RAM, SSD 128GB + HD 1TB) compartilhado com **n8n** e **Grafana** em Docker, com limites de CPU/RAM e armazenamento de arquivos temporários/mídia redirecionado para o HD de 1TB (`HD_STORAGE_PATH`).

---

## Arquitetura

```text
Fontes Públicas (RSS / JSON APIs)
        │
        ▼  httpx (async + headers realistas) + BeautifulSoup + feedparser
  Coletores Modulares (app/collectors/)
        │  - Whitelist estrita: ALLOWED_STORE_DOMAINS (Amazon BR + Mercado Livre)
        │  - Acessa matéria do agregador (ex: Canaltech/Tecnoblog), extrai o 1º link
        │    permitido e segue redirecionamentos (follow_redirects=True)
        │  - Descarta imediatamente itens sem link Amazon/ML ANTES do LLM
        ▼  Deduplicação 72h (permite reentrada se preço cair >= 5%)
  Conversor de Afiliados (app/services/affiliate.py)
        │  - Remove UTMs / tags de terceiros e bloqueia URLs de blogs/notícias
        │  - Amazon BR -> canonicaliza /dp/<ASIN> + ?tag={AMAZON_AFFILIATE_TAG}
        │  - Mercado Livre -> URL limpa do produto (ou aplica matt_tool/matt_word)
        ▼
  Filtro LLM via Google Gemini API (app/services/gemini_filter.py -> google-genai)
        │  - JSON estrito com gemini-2.5-flash (configurável via GEMINI_MODEL)
        │  - is_tech_hardware=false ou hype_score < 6 -> status="rejected"
        │  - Aprovadas -> status="pending"
        ▼
  SQLite com WAL ativado (app/database.py + app/models.py)
  Arquivos temporários / mídia -> HD de 1TB (${HD_STORAGE_PATH})
        │
        ▼  REST API protegida por X-API-Key (rede Docker externa do n8n + porta 8001)
  n8n local (http://deals-api:8001) ──► Telegram
```

### Estrutura do Projeto

```text
.
├── app/
│   ├── main.py                     # Endpoints FastAPI e ciclo de vida
│   ├── config.py                   # Configurações tipadas via .env (pydantic-settings)
│   ├── database.py                 # Engine SQLAlchemy + SQLite WAL PRAGMAs
│   ├── models.py                   # Tabela `offers` e enum `OfferStatus`
│   ├── schemas.py                  # Contratos Pydantic (requests, responses e Gemini JSON)
│   ├── security.py                 # Validação constant-time do header X-API-Key
│   ├── logging_config.py           # Logs estruturados em JSON
│   ├── collectors/
│   │   ├── base.py                 # Interface BaseCollector, RawOffer, parser de preço/cupom
│   │   ├── rss_collector.py        # Coletor assíncrono de feeds RSS/Atom
│   │   ├── json_api_collector.py   # Coletor genérico de APIs JSON públicas
│   │   └── registry.py             # Carregador de sources.json + RSS_FEEDS
│   └── services/
│       ├── affiliate.py            # Limpeza de URL, hash determinístico, Amazon/ML/Shopee
│       ├── gemini_filter.py        # Cliente assíncrono Google Gemini (`google-genai`) com JSON estrito
│       └── pipeline.py             # Orquestração, isolamento de falhas e regra das 72h / -5%
├── tests/                          # Testes unitários e de integração (pytest)
├── sources.json                    # Fontes configuráveis de coleta (RSS e JSON API)
├── Dockerfile                      # Imagem enxuta python:3.11-slim (usuário não-root UID 1000)
├── docker-compose.yml              # Serviço `deals-api` (1 vCPU / 512MB RAM, HD 1TB, rede n8n)
├── requirements.txt
└── .env.example
```

---

## Deploy no Servidor Local Ubuntu (Ryzen 5 2500U / 12GB RAM / SSD 128GB + HD 1TB)

### 1. Descobrir o nome da rede Docker do n8n

No servidor Ubuntu, verifique qual rede Docker o container do `n8n` utiliza:

```bash
docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' n8n
```

Anote esse nome (ex.: `n8n_default` ou `infra_net`) para preencher `N8N_DOCKER_NETWORK` no `.env`.

### 2. Preparar os diretórios no HD de 1TB

Crie os diretórios de arquivos temporários e mídia no ponto de montagem do HD de 1TB com permissão para o usuário não-root do container (`UID/GID 1000`):

```bash
sudo mkdir -p /mnt/hd1tb/afiliados-youtube/tmp /mnt/hd1tb/afiliados-youtube/media
sudo chown -R 1000:1000 /mnt/hd1tb/afiliados-youtube
```

### 3. Configurar variáveis de ambiente

```bash
cp .env.example .env
# Gere uma chave de API forte:
openssl rand -hex 32
```

Edite o arquivo `.env` e defina pelo menos:
- `API_KEY`: chave gerada acima (usada no n8n no header `X-API-Key`).
- `LLM_PROVIDER`: provedor de IA para filtro de qualidade (`ollama` ou `gemini`, padrão `ollama`).
- `OLLAMA_URL`: endpoint do Ollama local ou na rede (padrão `http://100.78.192.97:11434`).
- `OLLAMA_MODEL`: modelo do Ollama (padrão `qwen2.5:7b`).
- `GEMINI_API_KEY`: sua chave da API do Google Gemini (usada se `LLM_PROVIDER=gemini` ou como fallback automático caso o Ollama falhe).
- `GEMINI_MODEL`: modelo Gemini (padrão `gemini-2.5-flash`).
- `ALLOWED_STORE_DOMAINS`: whitelist de domínios aceitos (padrão `amazon.com.br,amzn.to,mercadolivre.com.br,mercadolivre.com,meli.la`).
- `AMAZON_AFFILIATE_TAG`: sua tag de associado da Amazon Brasil (ex.: `meucanaltech-20`).
- `HD_STORAGE_PATH`: caminho no HD de 1TB (ex.: `/mnt/hd1tb/afiliados-youtube`).
- `N8N_DOCKER_NETWORK`: nome da rede Docker externa do `n8n`.

### 4. Subir o container

```bash
docker compose up -d --build
```

> **Limites de recursos:** `deals-api` está limitado a `cpus: "1.0"` e `mem_limit: "512m"` no `docker-compose.yml` para conviver com folga ao lado do `n8n` e do `Grafana` sem travar o notebook. Caso um worker de vídeo com FFmpeg seja adicionado no futuro, utilize `cpus: "2.0"`, `mem_limit: "1500m"` e as flags `-threads 3 -preset veryfast` no FFmpeg.

### 5. Configurar fontes em `sources.json` (ou `.env`)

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

Verifica saúde da API, conectividade e modo `WAL` do SQLite, e conectividade com a API do Google Gemini + disponibilidade do modelo configurado:

```bash
curl -s "${API_URL}/health" | jq .
```

Exemplo de resposta:
```json
{
  "status": "ok",
  "timestamp": "2026-11-27T17:30:00Z",
  "database": {
    "ok": true,
    "detail": "Database reachable",
    "journal_mode": "wal",
    "model": null,
    "model_available": null
  },
  "gemini": {
    "ok": true,
    "detail": "Gemini API reachable and model available",
    "journal_mode": null,
    "model": "gemini-2.5-flash",
    "model_available": true
  }
}
```

### 2. Disparar Coleta e Filtro (`POST /scrape/run`)

Executa coletores + conversão de afiliados + curadoria via Google Gemini em background (`BackgroundTasks`):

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

### 5. Ingerir Ofertas via Webhook / n8n (`POST /offers/ingest`)

Permite que workflows do n8n, scrapers externos ou bots de Telegram enviem ofertas diretamente em JSON para serem deduplicadas, convertidas em link de afiliado, avaliadas pela IA (Ollama/Gemini) e salvas no banco:

```bash
curl -s -X POST "${API_URL}/offers/ingest" \
  -H "X-API-Key: ${API_KEY}" \
  -H "Content-Type: application/json" \
  -d '{
    "offers": [
      {
        "title": "SSD Kingston NV3 1TB M.2 NVMe",
        "url": "https://www.amazon.com.br/dp/B0DBR3DZVD?tag=outro-20",
        "price": 349.90,
        "old_price": 479.90,
        "store": "Amazon",
        "coupon": "TECH50"
      }
    ]
  }' | jq .
```

---

## Fluxo Recomendado no n8n Local

Como o container `deals-api` está conectado diretamente à rede Docker externa do `n8n`, utilize o hostname interno `deals-api` (sem precisar expor para a internet):

1. **Workflow de Coleta (Schedule Trigger a cada 15–30 min):**
   - HTTP Request `POST http://deals-api:8001/scrape/run` com header `X-API-Key`.
2. **Workflow de Postagem no Telegram (Schedule Trigger a cada 10–15 min):**
   - HTTP Request `GET http://deals-api:8001/offers/pending?limit=3` com header `X-API-Key`.
   - Split Out em `offers`.
   - Nó Telegram envia `title`, `price`, `old_price`, `coupon`, `category`, `hype_score` e `affiliate_url` (com `image_url`).
   - HTTP Request `POST http://deals-api:8001/offers/{{ $json.id }}/mark-posted` com header `X-API-Key`.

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
