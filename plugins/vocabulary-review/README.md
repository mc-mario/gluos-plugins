# Vocabulario (repetición espaciada)

Convierte en tarjetas de repetición espaciada el vocabulario de una nota de Gluos.

- Lee la nota cuyo título diga **Vocabulario** (se puede cambiar en Ajustes). Cada tarjeta puede escribirse con dos líneas `**Anverso:** …` y `**Reverso:** …`, o en una sola línea como `anverso || reverso`; los encabezados de la nota se usan como categoría.
- Si una tarjeta trae una anotación de Obsidian como `<!--SR:!2027-05-25,170,270-->`, respeta su fecha, intervalo y facilidad. Si luego editas esa anotación en la nota, el plugin adopta el cambio; lo que repases en Gluos se guarda aparte.
- Al mostrar la respuesta ves el reverso, separado del anverso y con el término destacado; después marcas **Otra vez**, **Difícil**, **Bien** o **Fácil**.
- La tarjeta del día aparece en la pantalla **Vocabulario** y en Home mientras haya algo por repasar.
- Un cron dos veces al día (6:00 y 18:00) vuelve a leer la nota; el botón **Actualizar desde la nota** lo hace al momento.
- Si la nota no está o no se puede leer, las tarjetas que ya tienes siguen disponibles para repasar.

## Ajustes

- **Nota de vocabulario**: título de la nota con las tarjetas (por defecto, `Vocabulario`).
