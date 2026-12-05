# Modo de prueba de conversaciones

Esta versión incorpora un ensayo por destinatario para WhatsApp, Telegram User
Bot y Telegram BotFather en el servicio de PecadosVIP.

**Los demás contactos continúan en producción. Las respuestas de ensayo también
son mensajes reales cuando el canal está vinculado y el ensayo está activo.**
Este modo no pausa el servicio ni simula el proveedor.

## Selección de destinatarios

El panel permite seleccionar hasta **20 destinatarios por transporte**, de forma
independiente por transporte. Guardar exige confirmación explícita y los permisos
habituales de administración.

Luis puede introducir los destinatarios directamente en su panel; no necesita
enviarlos por chat. Marca **Probar WhatsApp**, **Probar Telegram User Bot** o
**Probar BotFather**, completa los campos de los transportes elegidos y guarda.
La validación local avisa antes de enviar datos y el servidor vuelve a validarlos.
El estado muestra si el ensayo está activo y cuántos destinatarios tiene cada
transporte. Los valores guardados no se vuelven a mostrar. El botón de reinicio
renueva únicamente el ensayo.

El panel muestra un aviso visible: **textos, audios y vídeos compartidos con producción**.
Editar ese contenido afecta también respuestas reales; probar el flujo con el
contenido actual evita modificarlo. El aviso no es un aislamiento de contenidos.

| Transporte | Dato que debe verificarse antes de seleccionar |
| --- | --- |
| WhatsApp | Número internacional del celular cliente autorizado, comenzando por `+`. |
| Telegram User Bot | ID numérico positivo del chat privado cliente autorizado. |
| Telegram BotFather | ID numérico positivo del chat privado cliente autorizado para ese bot. |

El ID de chat de Telegram **no es el `api_id`**, el teléfono ni el nombre de
usuario. User Bot y BotFather tienen selecciones independientes. No se obtiene
un ID válido suponiéndolo a partir de esos otros datos.

El ensayo utiliza las cuentas o bots ya configurados para el servicio. No requiere
crear otro bot ni presupone usar una cuenta personal. No genera credenciales,
tokens ni sesiones nuevas. Si un canal aún no está vinculado, esa vinculación
debe completarse por su procedimiento habitual y con autorización del titular;
activar el ensayo no la sustituye. No recuperar credenciales de documentos ni
incluirlas en informes.

La configuración independiente es `data/conversation_test_policy.json`. Guarda
hashes de las identidades por transporte. El panel devuelve cantidades, sin
devolver números, IDs ni hashes. El antiguo `test_mode.json` no activa este
aislamiento ni se migra automáticamente.

## Estado, reinicio y regreso a producción

Sólo los destinatarios seleccionados pasan al estado de ensayo. Se separan fases,
idioma y deduplicación del historial productivo. Los demás conservan su recorrido
real y los controles existentes de frecuencia y seguridad.

- WhatsApp y Telegram User Bot guardan el estado de ensayo en
  `data/conversation_tests/<revision>/`, separado de sus archivos productivos.
- BotFather mantiene el ensayo separado en memoria por revisión, igual que su
  estado productivo en memoria. Reiniciar ese proceso pierde ambos estados en
  memoria, como sucedía antes. Al abrir una generación nueva se descarta la
  caché de ensayo anterior; no hay archivo histórico de BotFather. Los grupos
  conservan su comportamiento productivo previo y nunca pertenecen al ensayo
  privado.
- Guardar una selección, activar de nuevo o reiniciar el ensayo aumenta la
  generación y abre un ciclo limpio para todos los transportes seleccionados
  del servicio, aunque sólo se haya editado uno. Una primera interacción de
  contenido, sin interacción previa en ese ciclo, usa Paso 1. Las llamadas o
  notas tratadas como llamadas conservan la respuesta propia del transporte;
  en WhatsApp y User Bot una llamada también avanza la fase. No se reinicia la
  última conversación real.
- `/start` en BotFather reinicia sólo el estado correspondiente a la ruta actual
  del chat. Un chat seleccionado no reinicia su historial productivo con ese
  comando mientras está en ensayo.
- Desactivar devuelve los contactos a su historial productivo anterior. Guardar,
  reiniciar o desactivar el ensayo no reinicia los procesos productivos, elimina
  sesiones ni borra historiales productivos. Los archivos de ensayos anteriores
  de WhatsApp y User Bot se conservan; no hay limpieza automática destructiva.

El idioma se determina con las reglas habituales del transporte a partir del
contenido, con sus valores provisionales cuando aún no hay evidencia. Para
ensayar una llamada en un idioma concreto, enviar primero un texto inequívoco en
ese idioma dentro del ensayo autorizado. Ya no se siembra un idioma sobre el
historial real desde el antiguo control de reinicio.

Los mensajes, audios y vídeos siguen siendo los configurados para el servicio. El
aislamiento del estado no crea otra biblioteca de contenido: editar los mensajes
audios o vídeos puede afectar también las respuestas productivas.

## Límites y cambios durante una entrega

Cada interacción conserva su ruta y revisión; el worker vuelve a comprobarlas
antes de los efectos externos. Reiniciar o revocar el ensayo invalida sus entregas
pendientes. Una edición ajena al destinatario no cancela una entrega productiva
que continúa en producción. No se puede retirar una petición que ya llegó al
proveedor.

WhatsApp puede recibir una identidad LID sin número telefónico (PN) ni alias
resoluble. Mientras haya destinatarios WhatsApp de prueba activos, una identidad
LID sin resolver y sin coincidencia válida se bloquea antes de responder,
rechazar llamadas o alterar estado. Esto puede afectar también a terceros cuya
identidad no pueda resolverse. No se infiere su número.

Si falta el archivo de política, se conserva el funcionamiento anterior. Si el
archivo existe pero es inválido o ilegible, se bloquean las interacciones de los
canales hasta repararlo. El panel permite recuperar la configuración guardando
una selección completa válida.

## Comprobación

Después del despliegue, verifica la versión, la salud del servicio y los canales
vinculados. Para probar un canal, selecciona un destinatario propio o autorizado
y comprueba el ciclo inicial, su reinicio, la revocación y el regreso al historial
productivo al desactivar el ensayo. El servicio usa las sesiones y los datos
persistentes existentes en `/app/data`.

Las pruebas locales usan identidades sintéticas, datos temporales y clientes
simulados. Comprueban aislamiento y revocación en el código; no acreditan entrega
real, vinculación actual ni cancelación dentro de Telegram o WhatsApp.
