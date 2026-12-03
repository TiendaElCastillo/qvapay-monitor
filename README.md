# Monitor QUSD/CUP de QvaPay

Monitor **solo de lectura** para avisar por correo cuando haya ofertas `sell` de QUSD pagaderas en CUP (`BANK_CUP`) con un precio de **1.125 CUP/QUSD o menos**.

## Qué hace
- Consulta el mercado público de QvaPay mediante `GET /p2p`, una vez cada cinco minutos mediante GitHub Actions.
- Usa `type=sell`, `coin=BANK_CUP` y ordena por mejor tasa.
- Calcula CUP/QUSD como `receive / amount`.
- Avisa una vez por oferta nueva que cumpla el límite. Solo vuelve a avisar si el precio baja al menos 1 CUP/QUSD o si aumenta de forma importante la cantidad disponible.
- Incluye el coste de la cantidad disponible y un margen **bruto orientativo** si se revendiera a 1.220 o 1.250 CUP/QUSD.
- Guarda solo UUID, precio y cantidad de ofertas avisadas en `data/seen_offers.json`. Nunca guarda claves allí.

## Lo que NO hace
No compra, no toma ofertas, no vende, no marca pagos, no retira QUSD, no envía fondos a wallets y no interactúa con Central One. El permiso de QvaPay debe ser exclusivamente `p2p:read`.

La meta de 100 QUSD para recargar Central One es una referencia de planificación. Las compras hechas manualmente no se descuentan de esa meta automáticamente; el monitor no debe asumir que una oferta avisada fue comprada.

Los márgenes mostrados son antes de comisiones, costes de retiro y otros gastos. No garantizan que exista un comprador para 1.220 o 1.250 CUP.

## Configuración necesaria
En GitHub abre **Settings → Secrets and variables → Actions → New repository secret** y crea estos tres secretos:

| Nombre | Valor |
|---|---|
| `QVAPAY_API_TOKEN` | Token de QvaPay creado con permiso **solo `p2p:read`**. No uses el token de inicio de sesión ni marques permisos de compra, venta, transferencia o retiro. |
| `RESEND_API_KEY` | Clave API de Resend creada con permiso **Sending access** (solo enviar correos, no Full access). |
| `ALERT_EMAIL` | Tu dirección privada de correo para recibir las alertas. Añádela solo como secreto; no la escribas en los archivos públicos. |

El workflow usa el `GITHUB_TOKEN` temporal de GitHub para guardar el registro de ofertas; no hay que crearlo manualmente.

El remitente inicial es `Alertas QUSD <onboarding@resend.dev>`. En la cuenta gratuita de Resend puede ser necesario verificar el correo de destino y completar la configuración de envío. Para usar una dirección propia como remitente, Resend requiere verificar un dominio.

## Prueba del correo
Después de añadir los secretos, abre **Actions → Monitor QUSD QvaPay → Run workflow**, marca **Enviar un correo de prueba** y ejecuta el workflow. Esa opción envía un mensaje de prueba y no consulta ni opera en QvaPay.

Si no marcas la prueba, la ejecución manual consulta el mercado. El horario automático está configurado cada cinco minutos, pero GitHub puede retrasar ejecuciones programadas y no garantiza alertas instantáneas.

## Fuentes oficiales
- QvaPay: https://www.qvapay.com/docs/p2p/list
- QvaPay: https://www.qvapay.com/docs/auth/tokens
- QvaPay comisiones de monedas: https://www.qvapay.com/coins
- Resend: https://resend.com/pricing
- GitHub Actions: https://docs.github.com/es/actions/reference/workflows-and-actions/workflow-syntax
