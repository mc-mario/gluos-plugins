# BookOrbit + Hardcover

Conecta Gluos con [BookOrbit](https://bookorbit.app) (tu servidor de biblioteca y sincronización con KOReader) y [Hardcover](https://hardcover.app): busca libros en ambos, une la ficha de Hardcover con tu progreso y tus anotaciones de BookOrbit, saca una tarjeta al mencionar un libro, lo añade a tus listas de Hardcover y actualiza su estado, su progreso y tu diario de lectura.

## Qué hace

- **Buscar y mencionar libros.** Con `@` en una nota o en la barra de comandos, a partir de tres letras aparecen los libros de Hardcover y de tu BookOrbit. Al elegir uno puedes insertar una ficha viva o añadirlo a tu lista por defecto.
- **Ficha unida.** El asistente puede buscar (`search`), abrir un libro (`book`) y comprobar el estado y progreso en las dos apps. La ficha insertada en una nota muestra, dentro de «Ver», las anotaciones (subrayados y notas), los marcadores, las entradas de diario y la reseña del libro en BookOrbit.
- **Leyendo ahora.** Un bloque de Home se actualiza dos veces al día (06:00 y 18:00) solo con los libros que BookOrbit tiene en lectura (no añade los que solo están como leyendo en Hardcover), con su portada de BookOrbit, el porcentaje y la fecha de última lectura; cada fila abre el lector de BookOrbit en el archivo principal del libro (`/read/:bookId/:fileId?format=…`) para seguir leyendo. Si no hay nada en lectura, se retira. Cada fila ofrece «Ocultar de «Leyendo ahora»» (mantener pulsado o deslizar en el móvil, pasar el ratón o clic derecho en el escritorio): el libro pasa a «Libros ocultos» en los ajustes, guardado por su id, y la tarjeta se redibuja sin él.
- **Progreso.** `progress` junta los libros en lectura y su porcentaje.
- **Notas, subrayados, marcadores y palabras.** `notes` lee las anotaciones, marcadores, diario y reseña de BookOrbit, y las notas, reseñas y diario de Hardcover. `words` extrae los subrayados cortos que parecen palabras o expresiones. BookOrbit no guarda un vocabulario aparte: sus palabras son subrayados.
- **Listas y escritura.** `lists` lee tus listas de Hardcover; `add_to_list` añade un libro a una lista (y crea la lista si no existe), o lo marca en el estante «Quiero leer» / «Want to Read» si se pide ese nombre y no hay una lista propia con él; `set_status` cambia estado, nota y notas privadas; `update_progress` guarda porcentaje o página; `log_journal` escribe una nota en el diario de lectura de Hardcover.

## Configuración

En Gluos, Ajustes → Plugins → BookOrbit + Hardcover. La página tiene tres grupos y, al guardar, comprueba cada servicio: a la cabeza de BookOrbit y de Hardcover dice si responde y como quién (`Conectado como mario`), o qué ajuste falla, debajo de ese ajuste.

**BookOrbit**

1. **Dirección.** Por ejemplo `http://192.168.1.20:6718`; no tiene valor por defecto. Si Gluos va en Docker, `localhost` es el contenedor: usa la IP de tu red o el nombre del contenedor de BookOrbit. Si nada responde ahí, o lo que responde no es BookOrbit, la comprobación lo dice bajo la dirección; si lo que lo impide es el permiso de red local del plugin o que BookOrbit tiene las claves de API desactivadas, lo dice a la cabeza del grupo.
2. **Clave de API.** En BookOrbit: Ajustes → Tú → Claves de API. Sirve una clave de solo lectura; para nada de este plugin hace falta escribir en BookOrbit. La clave se manda como `Authorization: Bearer`. Si BookOrbit la rechaza, la comprobación lo dice bajo la clave.

**Hardcover**

3. **Token de API.** En https://hardcover.app/account/api. Es opcional: sin él, la comprobación dice `Sin token: lo de Hardcover espera`, las herramientas de Hardcover avisan de que falta y el plugin sigue leyendo BookOrbit.
4. **Lista por defecto.** Se elige de lo que hay en tu Hardcover (hace falta el token): el estante «Quiero leer» (`Want to read`, el valor por defecto; en Hardcover es el estante de estado, así que el plugin lo marca con `set_status` en vez de crear una lista) y tus listas, con cuántos libros tiene cada una. Una lista elegida se guarda por su id, así que renombrarla en Hardcover no la pierde; si la borras, el plugin no crea otra con ese número y te pide que elijas. También puedes escribir un nombre nuevo: la lista se crea con el primer libro. Lo guardado antes por nombre sigue valiendo.

**Leyendo ahora**

5. **Libros ocultos.** Los libros que BookOrbit tiene en lectura y no quieres ver en la tarjeta: se eligen de esos libros, buscando por título o autor, y se guardan por su id de BookOrbit (la página los nombra por su título), así que ocultar *Dune* no oculta *Dune Messiah*. Ocultar un libro desde la tarjeta guarda también su id. Una fila escrita a mano con un título (o parte de él), como las guardadas antes de la 0.5.0, sigue ocultando los libros que lo contienen. Lo guardado antes como texto separado por comas se convierte en filas la primera vez que el plugin se ejecuta.

El plugin necesita `local_network: true` para llegar al BookOrbit de tu red; Gluos pide permiso al encenderlo. Las escrituras en Hardcover están bajo `external:hardcover_write`: hasta que Autonomía lo permita, `add_to_list`, `set_status`, `update_progress` y `log_journal` no envían nada y lo dicen.

## Notas sobre las APIs

- **BookOrbit** se usa bajo `/api/v1` con la clave de API. Las rutas `/notebook/*` están reservadas a la app atestiguada y rechazan claves de API, así que las notas globales se leen con `/annotations` (subrayados y notas) y los marcadores, el diario y la reseña se leen por libro con `/books/:id/bookmarks`, `/books/:id/journal` y `/books/:id`. Si BookOrbit rechaza el diario u otra de esas rutas para claves de API, la herramienta `notes` sigue devolviendo lo que sí está permitido en vez de fallar entera.
- **Hardcover** se usa en su GraphQL público `https://api.hardcover.app/v1/graphql` con `Authorization: Bearer <token>`. El progreso de Hardcover es una fracción 0–1; la de BookOrbit, un porcentaje 0–100.
- Las dos apps se unen por el id de Hardcover que BookOrbit guarda en el libro; si no está, se busca por título y autor. El progreso y las notas de BookOrbit tienen prioridad cuando ambas existen.
- Ninguna clave se devuelve en respuestas, tarjetas ni errores. No se siguen redirecciones para no filtrar el token.
