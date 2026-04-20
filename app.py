"""
Backend da demonstração GCP: lista PDFs no bucket e envia para Gemini (Vertex AI).
Variáveis de ambiente:
  GOOGLE_CLOUD_PROJECT — ID do projeto
  GCS_BUCKET — nome do bucket (sem gs://)
  GOOGLE_APPLICATION_CREDENTIALS — caminho absoluto do JSON da conta de serviço (recomendado em dev)
  VERTEX_LOCATION — região (ex.: us-central1)
  GEMINI_MODEL — opcional
  GEMINI_MAX_OUTPUT_TOKENS — limite de saída do modelo (padrão 8192; antes 2048 cortava respostas longas)
  GCE_METADATA_MTLS_MODE — use `strict` só se precisar de mTLS no metadata; caso contrário o app força `none` (HTTP no MDS)
  FRONTEND_STATIC_DIR — opcional; pasta com index.html para servir SPA na mesma origem (dev monorepo legado)
  CORS_ORIGINS — opcional; `*` ou lista separada por vírgulas (ex.: http://127.0.0.1:5500) para front em outra origem
"""

from __future__ import annotations

import os
import traceback
from pathlib import Path
from typing import Any


def _configure_gce_metadata_transport() -> None:
    """Evita HTTPS/mTLS no metadata server quando o stack mTLS do guest não bate com o Python.

    Com `GCE_METADATA_MTLS_MODE=default`, o `google-auth` pode usar https://metadata.google.internal
    e falhar com SSLCertVerificationError; `/api/health` pode passar até o primeiro refresh de token.
    Só respeitamos `strict` se você definir explicitamente (workloads que exigem mTLS no MDS).
    """
    if (os.environ.get("GCE_METADATA_MTLS_MODE") or "").strip().lower() != "strict":
        os.environ["GCE_METADATA_MTLS_MODE"] = "none"


def _configure_ssl_ca_bundle() -> None:
    """Garante bundle de CA para APIs Google (Storage, Vertex) via TLS público."""
    for key in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        p = (os.environ.get(key) or "").strip()
        if p and not Path(p).is_file():
            os.environ.pop(key, None)

    if os.environ.get("SSL_CERT_FILE") and Path(os.environ["SSL_CERT_FILE"]).is_file():
        os.environ.setdefault("REQUESTS_CA_BUNDLE", os.environ["SSL_CERT_FILE"])
        return
    if os.environ.get("REQUESTS_CA_BUNDLE") and Path(os.environ["REQUESTS_CA_BUNDLE"]).is_file():
        os.environ.setdefault("SSL_CERT_FILE", os.environ["REQUESTS_CA_BUNDLE"])
        return

    for path in (
        "/etc/ssl/certs/ca-certificates.crt",  # Debian/Ubuntu
        "/etc/pki/tls/certs/ca-bundle.crt",  # RHEL/CentOS
    ):
        if Path(path).is_file():
            os.environ["SSL_CERT_FILE"] = path
            os.environ["REQUESTS_CA_BUNDLE"] = path
            return
    try:
        import certifi

        ca = certifi.where()
        if Path(ca).is_file():
            os.environ["SSL_CERT_FILE"] = ca
            os.environ["REQUESTS_CA_BUNDLE"] = ca
    except ImportError:
        pass


_configure_gce_metadata_transport()
_configure_ssl_ca_bundle()

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None  # type: ignore[misc, assignment]

import google.auth
from flask import Flask, jsonify, request, send_from_directory
from google.auth.exceptions import DefaultCredentialsError
from google.cloud import storage
import vertexai
from vertexai.generative_models import GenerativeModel, Part

_BACKEND_DIR = Path(__file__).resolve().parent
if load_dotenv is not None:
    load_dotenv(_BACKEND_DIR / ".env")

app = Flask(__name__)


def _resolve_frontend_dir() -> Path | None:
    """Pasta estática opcional (mesma origem que /api). Repositório backend-only: omita ou deixe vazio."""
    raw = (os.environ.get("FRONTEND_STATIC_DIR") or "").strip()
    if raw:
        p = Path(raw).expanduser().resolve()
        if p.is_dir() and (p / "index.html").is_file():
            return p
        return None
    legacy = _BACKEND_DIR.parent / "frontend"
    if legacy.is_dir() and (legacy / "index.html").is_file():
        return legacy.resolve()
    return None


_FRONTEND_DIR = _resolve_frontend_dir()

_cors_origins = (os.environ.get("CORS_ORIGINS") or "").strip()
if _cors_origins:
    from flask_cors import CORS

    if _cors_origins == "*":
        CORS(app, resources={r"/api/*": {"origins": "*"}})
    else:
        origins = [x.strip() for x in _cors_origins.split(",") if x.strip()]
        if origins:
            CORS(app, resources={r"/api/*": {"origins": origins}})

BUCKET_NAME = os.environ.get("GCS_BUCKET", "").strip()
PROJECT_ID = (os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT", "")).strip()
LOCATION = os.environ.get("VERTEX_LOCATION", "us-central1")
MODEL_ID = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
PDF_PREFIX = os.environ.get("GCS_PDF_PREFIX", "")

# Saída curta (ex.: 2048) corta o texto no meio quando o modelo atinge o teto de tokens.
_default_max_out = 8192
try:
    _max_output_tokens = int(os.environ.get("GEMINI_MAX_OUTPUT_TOKENS", str(_default_max_out)))
except ValueError:
    _max_output_tokens = _default_max_out
_max_output_tokens = max(256, min(_max_output_tokens, 65536))

_GAC_PATH = (os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()


def _adc_ready() -> bool:
    """True se google.auth.default() encontrar credencial (ADC ou JSON em GOOGLE_APPLICATION_CREDENTIALS)."""
    try:
        google.auth.default()
        return True
    except DefaultCredentialsError:
        return False


def _gac_file_ok() -> bool:
    if not _GAC_PATH:
        return False
    return Path(_GAC_PATH).expanduser().is_file()


def _bucket() -> storage.Bucket | None:
    if not BUCKET_NAME:
        return None
    client = storage.Client(project=PROJECT_ID or None)
    return client.bucket(BUCKET_NAME)


_CREDENTIALS_HINT = (
    "Configure credenciais: (1) coloque o caminho absoluto do JSON da conta de serviço em "
    "GOOGLE_APPLICATION_CREDENTIALS no `.env` deste repositório, ou (2) rode "
    "`gcloud auth application-default login` (grava ADC no perfil do usuário; não usa CLOUDSDK_CONFIG isolado)."
)


@app.get("/api/health")
def health() -> Any:
    adc = _adc_ready()
    return jsonify(
        {
            "status": "ok",
            "bucket": BUCKET_NAME or None,
            "project": PROJECT_ID or None,
            "vertex_location": LOCATION,
            "model": MODEL_ID,
            "google_application_credentials_set": bool(_GAC_PATH),
            "google_application_credentials_file_ok": _gac_file_ok(),
            "adc_ready": adc,
            "credentials_hint": None if adc else _CREDENTIALS_HINT,
        }
    )


@app.get("/api/pdfs")
def list_pdfs() -> Any:
    if not BUCKET_NAME:
        return jsonify({"error": "GCS_BUCKET não configurado."}), 500
    try:
        b = _bucket()
    except DefaultCredentialsError:
        return (
            jsonify(
                {
                    "error": "Credenciais Google não encontradas (ADC).",
                    "hint": _CREDENTIALS_HINT,
                    "pdfs": [],
                }
            ),
            503,
        )
    if b is None:
        return jsonify({"error": "Bucket inválido."}), 500
    names: list[str] = []
    for blob in b.list_blobs(prefix=PDF_PREFIX or None):
        if blob.name.endswith("/"):
            continue
        if not blob.name.lower().endswith(".pdf"):
            continue
        names.append(blob.name)
    names.sort()
    return jsonify({"pdfs": names})


@app.post("/api/analyze")
def analyze() -> Any:
    if not BUCKET_NAME:
        return jsonify({"error": "GCS_BUCKET não configurado."}), 500
    if not PROJECT_ID:
        return jsonify({"error": "GOOGLE_CLOUD_PROJECT não configurado."}), 500

    body = request.get_json(silent=True) or {}
    object_name = (body.get("object_name") or "").strip()
    prompt = (body.get("prompt") or "").strip()
    if not object_name:
        return jsonify({"error": "Informe object_name (caminho do PDF no bucket)."}), 400
    if not prompt:
        prompt = (
            "Você é um assistente acadêmico. Leia o PDF e responda em português do Brasil. "
            "Entregue: (1) um resumo em 5 tópicos, (2) 3 insights acionáveis, "
            "(3) possíveis riscos ou limitações do conteúdo. Seja objetivo."
        )

    if not _adc_ready():
        return (
            jsonify({"error": "Credenciais Google não encontradas (ADC).", "hint": _CREDENTIALS_HINT}),
            503,
        )

    gs_uri = f"gs://{BUCKET_NAME}/{object_name}"
    try:
        vertexai.init(project=PROJECT_ID, location=LOCATION)
        model = GenerativeModel(MODEL_ID)
        pdf_part = Part.from_uri(gs_uri, mime_type="application/pdf")
        response = model.generate_content(
            [pdf_part, prompt],
            generation_config={
                "max_output_tokens": _max_output_tokens,
                "temperature": 0.2,
            },
        )
        text = (response.text or "").strip()
        try:
            cand = response.candidates[0] if response.candidates else None
            fr_name = getattr(cand.finish_reason, "name", str(cand.finish_reason)) if cand else ""
            if fr_name == "MAX_TOKENS" and text:
                text += (
                    "\n\n---\n*A resposta parou no limite de tokens de saída. "
                    "No servidor, aumente `GEMINI_MAX_OUTPUT_TOKENS` (até 65536, conforme o modelo).*"
                )
        except (AttributeError, IndexError, TypeError):
            pass
        if not text:
            return jsonify({"error": "Modelo não retornou texto.", "raw": str(response)}), 502
        return jsonify({"answer": text, "gs_uri": gs_uri})
    except DefaultCredentialsError:
        return (
            jsonify({"error": "Credenciais Google não encontradas (ADC).", "hint": _CREDENTIALS_HINT}),
            503,
        )
    except Exception as e:  # noqa: BLE001 — laboratório: diagnóstico opcional
        payload: dict[str, Any] = {"error": str(e)}
        if os.environ.get("FLASK_DEBUG") == "1":
            payload["detail"] = traceback.format_exc()
        return jsonify(payload), 500


if _FRONTEND_DIR is not None:

    def _send_frontend_file(relative: str) -> Any:
        """Serve arquivos estáticos quando FRONTEND_STATIC_DIR ou ../frontend existir."""
        base = _FRONTEND_DIR.resolve()
        candidate = (base / relative).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return "", 404
        if not candidate.is_file():
            return "", 404
        return send_from_directory(_FRONTEND_DIR, relative)

    @app.get("/")
    def spa_index() -> Any:
        return send_from_directory(_FRONTEND_DIR, "index.html")

    @app.get("/<path:subpath>")
    def spa_assets(subpath: str) -> Any:
        if subpath.startswith("api"):
            return "", 404
        return _send_frontend_file(subpath)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=os.environ.get("FLASK_DEBUG") == "1")
