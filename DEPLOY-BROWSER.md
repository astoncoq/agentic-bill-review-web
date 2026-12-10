# Deploy desde navegador (GitHub + Vercel)

## 1. GitHub
Sube el contenido de este paquete a la raíz del repositorio `agentic-bill-review-web`.
Los archivos existentes `package.json`, `src/`, `public/`, etc. se reemplazan.
Las carpetas nuevas importantes son `backend/` y `services/`.

## 2. Vercel: cambiar el proyecto a Services
En el proyecto ya conectado al repo:
Settings -> Build and Deployment -> Framework Preset -> Services.
Guarda el cambio.

## 3. Vercel: variable obligatoria
Settings -> Environment Variables:

ANTHROPIC_API_KEY = <la key facilitada por el director>

Recomendadas (el backend ya las fuerza a true si no existen):
ANTHROPIC_SSL_VERIFY = true
SSL_VERIFY = true

No uses NEXT_PUBLIC_ para la key.

## 4. Redeploy
El commit de GitHub disparará un deployment. Si cambiaste Settings después del commit, ve a Deployments y pulsa Redeploy sobre el último commit.

## 5. Comprobación
- `/` -> workspace unificado
- `/billing.html` -> consola Customer Bill; debe cargar el ciclo 2026-12-D01
- `/backend-health` -> debe devolver status ok y anthropicConfigured true
- `/agent.html` -> debe mostrar MCP conectado y los dos agentes arriba

## 6. Primer turno controlado
En `/agent.html`, rol Analista y perfil INDUSTRIALIZED:

¿Hay algo raro en el ciclo 2026-12-D01 antes de liberarlo?

Esperado por el escenario BR1 original: 63 facturas sin descuento de fidelidad y 3 duplicados.

No ejecutes el bill run ni gates G1/G2/G3 hasta confirmar que el estado actual del entorno es el esperado.
