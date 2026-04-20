# pratica-gcp-backend

API Flask (GCS + Vertex AI / Gemini) para a demo **Insight PDF**.

O roteiro completo de infraestrutura (VPC, VMs, nginx) está no repositório onde você mantém `docs/pratica-gcp-cloud-shell.md` (neste workspace de estudo, a pasta `docs/` na raiz do projeto pai).

## Requisitos

- Python 3.10+
- Projeto GCP com billing, bucket com PDFs e APIs (Storage, Vertex) habilitadas
- Credenciais: ADC (`gcloud auth application-default login`) ou `GOOGLE_APPLICATION_CREDENTIALS` apontando para um JSON de conta de serviço com permissões adequadas

## Configuração rápida

```bash
cp .env.example .env
# Edite .env com PROJECT_ID, bucket e região

python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

## Repositório front separado

Se o HTML/JS estiver em outro host/porta, defina no `.env` algo como `CORS_ORIGINS=*` ou origens explícitas. No `index.html` do front, descomente `window.__API_BASE__` apontando para esta API.

## Produção (VM)

Use `start_gunicorn.sh` ou o `systemd` descrito no guia Cloud Shell, com `WorkingDirectory` apontando para **esta pasta** após o `scp`/`git clone` na VM.
