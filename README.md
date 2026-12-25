# Monitor QUSD/CUP + ETECSA de QvaPay

Monitor **solo de lectura** que consulta por separado los dos mercados de venta de QUSD que interesan a Tienda El Castillo:
- Transferencia bancaria en CUP (`type=sell`, `coin=BANK_CUP`).
- Saldo móvil ETECSA (`type=sell`, `coin=ETECSA`).

El correo diario presenta primero CUP y, debajo, el mismo resumen para ETECSA. También compara cuánto cuesta conseguir 99 USDT netos en la wallet con cada mercado P2P o comprándolos directamente al proveedor.

## Formato del correo
El correo prioriza una conclusión fácil de leer y separa los importes de cada mercado:
- CUP: precios en CUP por QUSD y tramos redondeados a 25 CUP.
- ETECSA: precios en unidades de saldo móvil por QUSD y tramos redondeados a 10 unidades.
- Ambos incluyen cuatro cifras de mercado, las tres ofertas más baratas y señales públicas de los vendedores.
Está diseñado para pantallas de móvil y evita una tabla ancha.

## Filtros de alerta
- Precio máximo: **1.125 CUP por QUSD**.
- Cantidad disponible mínima por oferta: **5 QUSD**.
- En ofertas flexibles, comprueba además que el mínimo de orden no supere la cantidad disponible.
- Una oferta nueva genera aviso. Una oferta ya avisada vuelve a generar aviso si baja al menos 1 CUP/QUSD o aumenta su disponibilidad al menos 5 QUSD y 25 %.

## Lectura completa del mercado
- Lee todas las páginas públicas de ofertas abiertas de venta QUSD/CUP, no solo la primera página.
- QvaPay limita el listado a 100 resultados por página y recomienda espaciar las consultas. El monitor pagina hasta el total informado; si supera 20 páginas, se detiene y falla en vez de enviar un informe incompleto como completo.
- Cada alerta incluye el número total de ofertas y el precio mínimo/máximo, promedio simple, mediana y promedio ponderado por QUSD disponible.
- Incluye todos los tramos de precio del mercado redondeados a 25 CUP, y los promedios/mediana redondeados a 10 CUP.
- Si no hay ofertas que cumplan los dos filtros, envía un resumen diario del mercado a partir de las **18:00 (6:00 p. m.) en la zona `America/Havana`**. Las alertas de ofertas nuevas o mejoradas que cumplan los filtros siguen enviándose en cuanto se detectan; esos avisos no desplazan el resumen diario.
- Desde las 18:00 guarda una fotografía diaria del precio mínimo, mediana y promedio ponderado. Cada **5 días**, el primer ciclo disponible envía un correo independiente con cuánto subió o bajó cada indicador (CUP/QUSD y porcentaje), cuántas ofertas cumplen el filtro y una orientación para decidir si conviene revisar el límite. El límite no se modifica automáticamente.
- Cada correo de mercado incluye una estimación para comprar **100 QUSD**, retirar con una comisión de **1 QUSD** y recibir **99 USDT netos** en la wallet. Calcula el coste acumulado de las ofertas compatibles más baratas respetando si son fijas o flexibles.
- Para CUP compara el resultado con comprar directamente 99 USDT al proveedor por **1.200 CUP/USDT** (`DIRECT_USDT_CUP_RATE`).
- Para ETECSA hace la misma cuenta usando la tarifa directa del proveedor de **255 unidades de saldo móvil por USDT** (`DIRECT_USDT_ETECSA_RATE`).
- El umbral automático de alerta ETECSA se calcula para que el coste de 100 QUSD, después de perder 1 QUSD en el retiro, no supere el coste de comprar 99 USDT al proveedor: inicialmente **252,45 unidades de saldo por QUSD**. Sigue exigiendo al menos 5 QUSD disponibles.
- Al final convierte la referencia ETECSA a CUP usando la relación entre las dos tarifas de tu proveedor (**1.200 CUP / 255 de saldo**). Así compara ambos mercados en una unidad común, dejando claro que es una equivalencia derivada de tu proveedor y no una tasa oficial de cambio.
- Si las ofertas actuales no permiten completar los 100 QUSD respetando los importes fijos/flexibles, el correo indica que no puede calcular un precio final, en lugar de extrapolar el faltante. La estimación es una fotografía del mercado y puede cambiar antes de realizar las órdenes.

## Señales públicas del vendedor
El correo muestra KYC, teléfono verificado, Telegram verificado, valoración media, cantidad de valoraciones y operaciones P2P completadas que QvaPay publique.

Clasificación orientativa:
- **Buenas señales públicas**: KYC, teléfono y Telegram verificados; valoración al menos 4,8/5 con 10 o más valoraciones; 20 o más operaciones.
- **Señales intermedias**: KYC y al menos una verificación de contacto; valoración al menos 4,5/5 con 3 o más valoraciones; 5 o más operaciones.
- En los demás casos: **historial limitado / extrema precaución**.

Esta clasificación es una heurística, no una garantía de honestidad ni de que la operación vaya a completarse. Los campos ausentes se consideran no confirmados.

## Qué NO hace
No compra, no toma ofertas, no vende, no marca pagos, no retira QUSD, no envía fondos a wallets y no interactúa con Central One. El permiso de QvaPay debe ser exclusivamente `p2p:read`.

Los márgenes hipotéticos de reventa a 1.220 y 1.250 CUP se muestran como valores brutos. No descuentan comisiones, retirada ni otros gastos y no garantizan que exista un comprador.

## Configuración necesaria
En GitHub abre **Settings → Secrets and variables → Actions → New repository secret** y crea:

| Nombre | Valor |
|---|---|
| `QVAPAY_API_TOKEN` | Token de QvaPay con permiso **solo `p2p:read`**. No uses el token de inicio de sesión ni marques permisos de compra, venta, transferencia o retiro. |
| `GMAIL_APP_PASSWORD` | Contraseña de aplicación de Google creada con la verificación en dos pasos activa. No uses tu contraseña normal de Gmail. |
| `ALERT_EMAIL` | Tu dirección privada de correo para recibir las alertas. Añádela solo como secreto; no la escribas en los archivos públicos. |

Para comparar el coste de QUSD con tu compra directa de USDT, abre **Settings → Secrets and variables → Actions → Variables → New repository variable** y crea:

| Nombre | Valor inicial | Significado |
|---|---:|---|
| `DIRECT_USDT_CUP_RATE` | `1200` | CUP que pagas por cada USDT al proveedor mediante transferencia. |
| `DIRECT_USDT_ETECSA_RATE` | `255` | Unidades de saldo móvil que pagas por cada USDT al proveedor. Actualízalo cuando cambie esa tarifa. |

El objetivo de compra y la comisión de retirada están configurados por defecto en 100 QUSD y 1 QUSD; no requieren secretos adicionales.

El workflow usa el `GITHUB_TOKEN` temporal de GitHub para guardar el registro de ofertas; no hay que crearlo manualmente.

El remitente es la cuenta `tiendaelcastillo.recargas@gmail.com`, configurada en el workflow mediante `GMAIL_USER`. El envío utiliza Gmail SMTP (smtp.gmail.com, puerto 587, STARTTLS). La contraseña de aplicación se guarda únicamente en el secreto `GMAIL_APP_PASSWORD`.

## Prueba del correo
Después de añadir los secretos, abre **Actions → Monitor QUSD QvaPay → Run workflow**, marca **Enviar un correo de prueba** y ejecuta el workflow. Esa opción envía un mensaje de prueba y no consulta ni opera en QvaPay.

Si no marcas la prueba, la ejecución manual consulta el mercado. El horario automático consulta cada cinco minutos, desde el minuto 0 (00, 05, 10…). A partir de las 18:00 hora de Cuba, el primer ciclo disponible envía el resumen del día si aún no se ha enviado. GitHub puede retrasar o incluso omitir ejecuciones programadas durante periodos de alta carga; por eso las 18:00 son la hora objetivo, no una garantía de entrega exacta al minuto.

## Fuentes oficiales
- QvaPay: https://www.qvapay.com/docs/p2p/list
- QvaPay detalle de ofertas: https://www.qvapay.com/docs/p2p/detail
- QvaPay tokens: https://www.qvapay.com/docs/auth/tokens
- GitHub Actions: https://docs.github.com/en/actions
