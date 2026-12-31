# OpenMontage API (servidor para la app móvil)

Servidor FastAPI que expone el motor de OpenMontage a la app Android y ejecuta
los pipelines de forma automática con un agente LLM.

## Qué añade

- **API REST con token** para crear proyectos, lanzar etapas, aprobar, subir
  archivos, ver medios y escuchar eventos en vivo (SSE).
- **Agente automático**: por cada etapa lee su skill y su manifiesto, ejecuta
  herramientas de OpenMontage con `run_tool`, valida y guarda los artefactos
  con `save_artifact`, y cierra la etapa con `finish_stage`.
- **Reanudación**: las etapas se guardan como checkpoints de OpenMontage
  (`checkpoint_<etapa>.json`), así que un fallo o un reinicio continúa donde iba.
- **Puertas de aprobación**: las etapas con `human_approval_default: true`
  (por ejemplo `proposal`) se pausan en `awaiting_human`; la app las aprueba con
  `POST /api/projects/{id}/approve` y el agente sigue solo.

## Instalación

```bash
make setup                                   # entorno de OpenMontage (Python + Remotion + FFmpeg)
source .venv/bin/activate
pip install -r mobile_api/requirements-api.txt
```

## Configuración (.env en la raíz del repo)

| Variable | Obligatoria | Descripción |
|---|---|---|
| `OM_API_TOKEN` | Sí | Token largo y aleatorio. La app lo envía como `Authorization: Bearer <token>`. Sin token el servidor no arranca. |
| `OM_API_HOST` | No | Por defecto `0.0.0.0`. Usa `127.0.0.1` detrás de un proxy HTTPS. |
| `OM_API_PORT` | No | Por defecto `4760`. |
| `OM_LLM_PROVIDER` | No | `anthropic` (defecto), `openai`, `openrouter` u `ollama`. |
| `OM_LLM_API_KEY` | Sí (salvo ollama) | Clave del proveedor LLM. Se queda en el servidor. |
| `OM_LLM_MODEL` | No | Modelo. Defecto: `claude-sonnet-4-5` (anthropic), `gpt-4.1` (openai). |
| `OM_LLM_BASE_URL` | No | URL base para proveedores compatibles. |
| `OM_AGENT_MAX_STEPS` | No | Pasos máximos del agente por etapa (defecto 40). |
| `OM_AGENT_MAX_WALL_MINUTES` | No | Tiempo máximo por etapa (defecto 30). |
| `OM_API_ALLOW_NO_AUTH` | No | `1` solo para desarrollo local sin token. |
| `OPENMONTAGE_PROJECTS_DIR` | No | Carpeta de proyectos (por defecto `projects/`). |

Las claves de los proveedores de medios (ElevenLabs, fal.ai, OpenAI, Pexels…)
van en el mismo `.env`, igual que para OpenMontage normal. `GET /api/providers`
dice qué herramientas están disponibles con las claves actuales.

Genera un token:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

## Arranque

```bash
python -m mobile_api
```

Comprobación:

```bash
curl -H "Authorization: Bearer $OM_API_TOKEN" http://127.0.0.1:4760/api/health
```

## Endpoints

Todas las rutas exigen `Authorization: Bearer <token>` o `?token=<token>`
(necesario para SSE y descargas desde el teléfono o un WebView).

| Método | Ruta | Uso |
|---|---|---|
| GET | `/api/health` | Estado, versión y si el LLM está configurado |
| GET | `/api/pipelines` | Pipelines y sus etapas (produce, herramientas, puertas) |
| GET | `/api/providers` | Herramientas y proveedores disponibles; módulos omitidos |
| POST | `/api/projects` | Crear proyecto: `{"title", "pipeline", "style_playbook"?, "series"?, "notes"?, "platform"?, "duration_seconds"?, "reference_url"?}` |
| GET | `/api/projects` | Listar proyectos con su estado de trabajo |
| GET | `/api/projects/{id}` | Estado del tablero + trabajo + petición + mensajes |
| POST | `/api/projects/{id}/run` | Arrancar o continuar el agente |
| POST | `/api/projects/{id}/approve` | Aprobar la etapa que espera: `{"note"?}` y continuar |
| POST | `/api/projects/{id}/message` | Añadir instrucción del usuario: `{"text"}` |
| POST | `/api/projects/{id}/upload?filename=clip.mp4` | Subir archivo (cuerpo binario, máx. 500 MB) |
| GET | `/api/projects/{id}/events` | Eventos en vivo (SSE) |
| GET | `/api/projects/{id}/media/{ruta}` | Descargar video, audio, imagen o JSON del proyecto |
| GET | `/api/projects/{id}/thumb/{ruta}?w=640` | Miniatura JPEG (o póster del video) |

### Eventos SSE

Cada línea es `data: <json>`. Tipos:

- `hello`, `heartbeat`
- `job` (estado: `running`, `awaiting_human`, `completed`, `failed`)
- `stage_started`, `stage_completed`, `stage_awaiting_human`, `stage_failed`, `stage_approved`
- `agent_message` (texto del agente), `tool_started`, `tool_finished`, `artifact_saved`
- `job_finished`, `user_message`, `upload`, `project_created`

### Flujo típico

```bash
TOKEN=...
BASE=http://127.0.0.1:4760

# 1. Crear
PID=$(curl -s -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"title":"Mi primer video","pipeline":"animated-explainer","notes":"Explicar como funciona un panel solar"}' \
  $BASE/api/projects | python -c "import sys,json;print(json.load(sys.stdin)['project_id'])")

# 2. Ejecutar
curl -s -X POST -H "Authorization: Bearer $TOKEN" $BASE/api/projects/$PID/run

# 3. Ver estado (o escuchar $BASE/api/projects/$PID/events?token=$TOKEN)
curl -s -H "Authorization: Bearer $TOKEN" $BASE/api/projects/$PID

# 4. Si está en awaiting_human, aprobar y sigue solo
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"note":"Adelante"}' $BASE/api/projects/$PID/approve
```

## Seguridad

- Sin `OM_API_TOKEN` el servidor no arranca.
- Comparación de token en tiempo constante (`hmac.compare_digest`).
- No se sirve la interfaz web de Backlot. Backlot sigue siendo local
  (`127.0.0.1:4750`) y solo para desarrollo.
- Las rutas de media y subida se validan para que no salgan de la carpeta del
  proyecto.
- **Usa HTTPS**: pon el servidor detrás de Nginx, Caddy o Cloudflare Tunnel y
  no abras el puerto 4760 a Internet sin cifrar.
- Las claves de IA viven solo en el `.env` del servidor; la APK nunca las ve.

Ejemplo de proxy (Caddy):

```
api.tu-dominio.com {
    reverse_proxy 127.0.0.1:4760
}
```

## Notas

- `GET /api/providers` tarda ~15 s la primera vez (descubre las herramientas) y
  después queda en caché. `skipped_modules` lista módulos opcionales que no se
  pudieron importar (por ejemplo por falta de `websockets` o `Pillow`); instala
  las dependencias de `requirements.txt` para tener todas las herramientas.
- El agente necesita una clave LLM; sin ella `/run` y `/approve` devuelven 503.
- El coste real lo marcan los proveedores de medios configurados en el `.env`.
