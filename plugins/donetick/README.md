# Donetick

Conecta Gluos con tu Donetick (la aplicación de tareas del hogar en tu propio servidor).

## Qué hace

- **Tareas de hoy en Home**: una tarjeta con las tareas que vencen hoy y las que ya están vencidas, ordenadas por fecha. Cada fila empieza por un círculo que, al pulsarlo, la marca como completada en Donetick al momento. La tarjeta se vuelve a dibujar cada 30 minutos y después de cada cambio.
- **Herramientas para el asistente**: `list_chores` (leer las de hoy y las vencidas), `complete_chore` (marcar una hecha) y `create_chore` (crear una tarea de una vez o recurrente).
- **Orden «Nueva tarea»**: desde la barra de órdenes se crea una tarea escribiendo su nombre; entiende fechas sencillas en hora local, por ejemplo «Regar las plantas mañana 18:00» o «Pasar la aspiradora cada semana».
- `GET /api/v1/chores/history` da lo completado hoy para el resumen de la tarjeta, sin una llamada por tarea.

## Ajustes

El plugin se instala **apagado**. En Ajustes, en la página del plugin, rellena:

- **Dirección**: la dirección donde abres Donetick, por ejemplo `https://donetick.mc-mario.dev` o `http://192.168.10.213:2021`.
- **Token de API**: un token de larga duración, creado en Donetick en **Ajustes → API**. Se envía en la cabecera `secretkey` (no es el JWT de la sesión, que caduca). Se guarda como secreto y no aparece en registros, tarjetas ni errores.
- **Zona horaria** (opcional): por defecto `Europe/Madrid`; se usa para decidir qué es «hoy» y las horas locales de las tareas.

Al guardar, la página pregunta a Donetick por tus tareas y dice en la cabecera del grupo Donetick *Conectado* con cuántas tiene, o bajo el ajuste que falla qué pasa: que en la dirección no responde nada (o algo que no es Donetick), que Donetick no acepta el token o que la zona horaria no existe. Si Donetick está ocupado o falla, lo dice en la cabecera del grupo sin culpar a ningún ajuste. La comprobación no guarda nada.

Después enciende el plugin. Completar y crear tareas cambia algo fuera de Gluos y pasa por el permiso `donetick_chore` (por defecto automático al encenderlo; el dueño puede ponerlo en pedir aprobación o denegado en Ajustes).

## API que usa

- `GET /api/v1/chores/` → `{"res": [...]}`; `nextDueDate` viene en UTC (`null` en las tareas de una vez sin fecha).
- `POST /api/v1/chores/{id}/do` con `{"completedTime", "notes"}`.
- `POST /api/v1/chores/` con `nextDueDate`, `frequencyType`, `frequencyMetadata.time` en hora local e `isRolling: true` en las recurrentes (para no acumular retrasos).
- No usa `/eapi/v1`: ignora la recurrencia.
