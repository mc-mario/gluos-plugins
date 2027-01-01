# Vocabulario (repetición espaciada)

Convierte en tarjetas de repetición espaciada el vocabulario de una de tus notas de Gluos. No llama a ningún servicio
de fuera.

## Cómo se escribe una tarjeta

En la nota, cada tarjeta se escribe de una de estas dos formas:

```
**Anverso:** el gato
**Reverso:** the cat

el perro || the dog
```

- Los encabezados de la nota (`# Animales`) son la categoría de las tarjetas que les siguen.
- Si una tarjeta trae una anotación de Obsidian como `<!--SR:!2027-05-25,170,270-->`, respeta su fecha, intervalo y
  facilidad. Si luego editas esa anotación en la nota, el plugin adopta el cambio; lo que repases en Gluos se guarda
  aparte.
- Una línea con otra forma es la que parece una tarjeta y no lo es: una línea con `||` sin anverso o sin reverso, un
  `**Anverso:**` sin su `**Reverso:**` justo después, o un `**Reverso:**` sin su `**Anverso:**` justo antes (o
  cualquiera de los dos vacío). La comprobación de Ajustes dice cuántas hay.

## Elegir la nota

- En Ajustes, **Nota de vocabulario** es una de tus notas: la eliges con la búsqueda de la app. Se guarda la nota, no
  su título, así que puedes renombrarla o moverla y sigue elegida.
- Al activar el plugin sin ninguna elegida, busca la nota que se llame **Vocabulario** (si hay varias, la última
  cambiada) y la elige. Si no hay ninguna, crea la nota **Vocabulario** con una línea que dice para qué es y una
  tarjeta de ejemplo, y la elige. Puedes cambiarla por otra en Ajustes cuando quieras.
- Hasta la 0.5.0 el ajuste era el título de la nota: la primera vez que la 0.6.0 se ejecuta, elige la nota de ese
  título y desde entonces la guarda por lo que es.
- Si archivas o borras la nota elegida, el plugin no crea otra: tus tarjetas siguen para repasar, y la pantalla, la
  tarjeta de Home y la comprobación de Ajustes te piden que elijas otra.
- Crear la nota necesita el permiso `objects:create`; no escribe nunca en tus notas.

## Repasar

- Al mostrar la respuesta ves el reverso, separado del anverso y con el término destacado; después marcas **Otra
  vez**, **Difícil**, **Bien** o **Fácil**.
- La tarjeta del día aparece en la pantalla **Vocabulario** y en Home mientras haya algo por repasar.
- Un cron dos veces al día (6:00 y 18:00) vuelve a leer la nota; el botón **Actualizar desde la nota** lo hace al
  momento.
- Si la nota no está o no se puede leer, las tarjetas que ya tienes siguen disponibles para repasar.
