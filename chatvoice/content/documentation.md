---
title: Referencia de guiones
active_page: documentation
active_menu: documentation
toc: true
---

# Referencia de guiones

Todo lo que puedes escribir en un proyecto de _chatvoice_: archivos, sintaxis y comandos. Si es tu primera vez, empieza por [Tu primer bot](tutorial).

## Comandos { #comandos }

| Comando | Para qué |
|---|---|
| [`say`](#say) | Muestra un mensaje o una plantilla |
| [`listen`](#listen) | Espera la respuesta del usuario y la guarda |
| [`set`](#set) | Asigna un valor a una variable |
| [`llm`](#llm) | Pide una respuesta de texto al modelo de lenguaje |
| [`llm_extract`](#llm_extract) | Pide datos estructurados al modelo y los guarda en variables |
| [`solve`](#solve) | Salta a una estrategia o a una subconversación |
| [`return`](#return) | Devuelve un valor desde una subconversación |
| [`exec` / `.función`](#exec) | Ejecuta una función de `plugins/` |
| [`remember`](#remember) | Guarda un dato para las siguientes sesiones |
| [`sleep`](#sleep) | Pausa unos segundos |
| [`save_document`](#save_document) | Adjunta un documento a la conversación |
| [`list_documents`](#list_documents) | Lista los documentos guardados |
| [`load_document`](#load_document) | Carga un documento guardado |
| [`tag`](#tag) | Marca una sección en el registro (solo depuración) |
| [`tag_conversation`](#tag_conversation) | Etiqueta la conversación completa |
| [`info`](#info) | Muestra variables y estado (solo depuración) |

## Archivos del proyecto { #archivos }

El punto de entrada siempre es `main.yaml`. Lo demás es opcional y se carga desde carpetas con nombre fijo:

```text
mi_proyecto/
├── main.yaml        # el guion
├── resources/       # plantillas, prompts
│   ├── messages.yaml
│   └── prompts.yaml
├── plugins/         # funciones (exec)
│   └── utils.py
├── auth_flow.yaml   # subconversación
├── content/         # páginas markdown
├── templates/       # HTML propio
└── config.toml      # ajustes del chat
```

## `main.yaml` { #main-yaml }

```yaml
# Variables iniciales (slots)
slots:
  idioma: "es"
  intentos: 0

# Ajustes (en plantillas: _settings)
settings:
  _name_system: "Ana"

# Archivos dentro de resources/
templates:
  - messages.yaml
prompts:
  - prompts.yaml

# Archivos dentro de plugins/
plugins:
  - utils.py

# Estrategias: solve las ejecuta y vuelve
strategies:
  no_entendi:
    - say "No entendí eso."
    - .sumar intentos 1 | set intentos

# Subconversaciones: lista de archivos
conversations:
  - auth_flow.yaml

# El guion: se ejecuta de arriba abajo
script:
  - say "¡Hola! ¿Cómo te llamas?"
  - listen nombre
  - say "Encantada de conocerte, {nombre}."

# Opcional: corre al terminar la sesión
cleanup:
  - llm "Resume la conversación" | save_document "Resumen" "resumen"
```

Las subconversaciones se invocan por su nombre sin extensión: `solve auth_flow`.

## Plantillas y prompts { #plantillas }

### Plantillas (`resources/messages.yaml`) { #plantillas-formato }

Cada plantilla es una lista de variantes; `say` elige una al azar. Cada variante tiene uno o más mensajes (`MSG`), y cada mensaje un `TEXT`:

```yaml
saludo:
  - MSG:
      - TEXT: "¡Hola, {nombre}!"
      - TEXT: "Soy {_settings['_name_system']}."
  - MSG:
      - TEXT: "¡Qué gusto verte, {nombre}!"
```

Para responder según el valor de una variable, usa `SLOT` y `CASES`. Se elige el primer caso cuyo `VALS` contiene el valor; si ninguno coincide, se usa el último:

```yaml
animo:
  SLOT: estado
  CASES:
    - VALS: ["bien", "excelente"]
      MSGS:
        - MSG:
            - TEXT: "¡Me alegra mucho!"
    - VALS: ["mal"]
      MSGS:
        - MSG:
            - TEXT: "Lo siento, {nombre}."
    - VALS: []
      MSGS:
        - MSG:
            - TEXT: "Gracias por contarme."
```

### Prompts (`resources/prompts.yaml`) { #prompts }

Un nombre y su texto. Las `{variables}` se sustituyen antes de enviarlo al modelo:

```yaml
frase_del_dia: |
  Crea una frase del día muy general para hacer conversación; no hagas una pregunta.
resumir: |
  Resume en una línea lo que {nombre} dijo sobre su día.
```

### Variables guardadas

Las variables se reinician en cada sesión, salvo las que guardes con [`remember`](#remember): esas se cargan solas la próxima vez que el mismo usuario abra el bot. Por eso `if not nombre then solve pedir_nombre` pregunta el nombre solo la primera vez.

## Sintaxis de una línea { #sintaxis }

Una línea de guion es `comando argumento argumento ...`. Los argumentos con espacios van entre comillas.

### Variables en textos

`{variable}` dentro de un texto se sustituye por su valor:

```chatvoice
say "Tu nombre es {nombre} y tu idioma es {idioma}."
```

### Comentarios

```chatvoice
# Esta línea no se ejecuta
say "Esta sí"   # y esto tampoco
```

### Encadenar con `|`

El resultado de un comando pasa al siguiente como su último argumento:

```chatvoice
listen texto | .limpiar_texto | say
llm frase_del_dia | say
```

### Condiciones: `if` y `while` { #condiciones }

`if <condición> then <comando>` ejecuta el comando solo si se cumple. `while <condición> then <comando>` lo repite mientras se cumpla.

* Comparaciones: `==`, `!=`, `<`, `>`, `<=`, `>=`
* `not` niega una cláusula; `or` une varias.
* Los textos van entre comillas, para no confundirlos con variables.
* Una variable sola es verdadera si tiene valor: `if not nombre then ...`

```chatvoice
if idioma == "es" then say "¡Hola!"
if not estado == "ok" then solve no_entendi
if intentos > 3 or nombre == "anónimo" then say "Fin."
```

Con `while`, el comando se ejecuta **completo** en cada vuelta antes de revisar la condición otra vez. Si usas `while ... then solve estrategia`, la estrategia debe cambiar la variable de la condición:

```yaml
strategies:
  pedir_correo:
    - say "¿Cuál es tu correo?"
    - listen correo
    - .sumar intentos 1 | set intentos

script:
  - while intentos < 3 then solve pedir_correo
```

Si la variable nunca cambia, el bucle se detiene solo tras 1000 vueltas.

## Referencia de comandos { #referencia }

### say { #say }

```sintaxis
say <plantilla | "texto">
```

Muestra un mensaje. Si el argumento es el nombre de una [plantilla](#plantillas-formato), la usa; si no, muestra el texto. Sin argumento, muestra el resultado del comando anterior.

```chatvoice
say "Bienvenida"
say saludo
llm frase_del_dia | say
```

### listen { #listen }

```sintaxis
listen <variable>
```

Espera la respuesta del usuario y la guarda en la variable.

```chatvoice
listen correo
listen estado | .clasificar opciones | set estado
```

### set { #set }

```sintaxis
set <variable> <valor> [valor ...]
```

Un valor se guarda tal cual; varios se guardan como lista. Con `|` guarda el resultado del comando anterior. `set` no calcula: `set intentos intentos + 1` guarda la lista `["intentos", "+", "1"]`. Para operar, usa una función de `plugins/`.

```chatvoice
set edad 25
set _status "continue"
set colores rojo verde azul
listen texto | set texto_limpio
.sumar intentos 1 | set intentos
```

### llm { #llm }

```sintaxis
llm <prompt | "texto"> [variable]
```

Envía un prompt al modelo de lenguaje. El modelo recibe también el historial de la conversación. Con una variable, guarda la respuesta en ella. **La respuesta no se muestra sola:** para enseñarla al usuario, encadena `| say`.

```chatvoice
llm "Dime un chiste corto" | say
llm resumir resumen          # guarda la respuesta en la variable resumen
```

Forma de bloque, para separar las instrucciones (`system`) del mensaje (`user`):

```yaml
- llm:
    system: tono_amable
    user: "Responde a: {pregunta}"
    output: respuesta
- say "{respuesta}"
```

`system` y `user` buscan primero un prompt con ese nombre; si no existe, usan el texto.

### llm_extract { #llm_extract }

```sintaxis
llm_extract <prompt | "texto"> [variable]
```

Pide al modelo una respuesta **estructurada** (JSON) y guarda lo extraído en variables.

```chatvoice
llm_extract extraer_datos "{respuesta_usuario}" terminado
```

```yaml
- llm_extract:
    system: extraer_datos
    user: "{respuesta_usuario}"
    output: terminado
- if terminado == true then set _status "stop"
```

* Si el modelo devuelve un solo campo (`{"terminado": true}`), `output` queda con ese valor, listo para `if`/`while`.
* Si devuelve varios campos, `output` queda como diccionario. Las condiciones no leen campos internos (`terminado.campo`); en ese caso omite `output`.
* Sin `output`, cada campo se guarda como una variable con su propio nombre.

### solve { #solve }

```sintaxis
solve <estrategia | subconversación>
```

* Una **estrategia** se ejecuta y el guion sigue en la línea siguiente.
* Una **subconversación** (de la lista `conversations`) se ejecuta completa con una copia de las variables; al terminar, solo vuelven las que pase con [`return`](#return).

```chatvoice
solve no_entendi
solve auth_flow
```

### return { #return }

```sintaxis
return <variable>
```

Dentro de una subconversación, devuelve esa variable a quien llamó a `solve`. Si la variable no existe, el bot se detiene.

```chatvoice
set token "abc123"
return token
```

### exec y .función { #exec }

```sintaxis
exec <función> [argumento ...]
.<función> [argumento ...]
```

Ejecuta una función de Python cargada desde `plugins/`. Los argumentos son **expresiones**: escribe el nombre de la variable sin llaves, números o textos entre comillas. Con `|`, el resultado anterior se añade como último argumento.

```chatvoice
exec calcular_precio 100 descuento
.calcular_precio 100 descuento
.sumar intentos 1 | set intentos
```

```python
# plugins/utils.py
def sumar(a, b):
    return a + b
```

### remember { #remember }

```sintaxis
remember <variable> [valor]
```

Guarda una variable de forma permanente para este usuario y este proyecto; en la siguiente sesión ya tendrá valor. Con `|` y sin argumentos, guarda la variable que acaba de llenar `listen` o `set`.

```chatvoice
remember color_favorito "azul"
listen nombre | remember
```

### sleep { #sleep }

```sintaxis
sleep <segundos>
```

```chatvoice
sleep 2
```

### save_document { #save_document }

```sintaxis
save_document <título> <tipo> [variable] [etiqueta ...]
```

Adjunta un documento a la conversación, visible después en su ficha. Pensado para usarse en [`cleanup`](#cleanup).

* Con variable, guarda su contenido; las palabras siguientes son etiquetas del documento.
* Sin variable, guarda el resultado del comando anterior (`|`). Así no admite etiquetas: usa la forma de bloque.

```chatvoice
save_document "Sentimiento" "sentimiento" sentimiento positivo revisado
llm "Resume esta conversación" | save_document "Resumen" "resumen"
```

```yaml
- save_document:
    title: "Sentimiento"
    kind: "sentimiento"
    variable: sentimiento
    tags: [positivo, revisado]
```

### list_documents { #list_documents }

```sintaxis
list_documents [variable]
```

Lista los documentos guardados en **todas** las sesiones de este usuario con este bot, del más reciente al más antiguo. Cada entrada trae `uuid`, `title`, `created_at` y `updated_at`, sin el contenido.

```chatvoice
list_documents documentos
```

### load_document { #load_document }

```sintaxis
load_document <uuid | título> [variable]
```

Carga un documento guardado. Con un `uuid` busca ese documento; con un título, la versión más reciente con ese título.

```chatvoice
load_document "Resumen" resumen_anterior
say "{resumen_anterior[content]}"
load_document "019ff7fe-f296-7967-9bc8-09c5b35d9001" documento
```

### tag { #tag }

```sintaxis
tag <etiqueta> [descripción]
```

Marca el inicio de una sección en el registro de la conversación. En el chat solo la ven el equipo del proyecto y el personal; el participante no la ve. No se guarda en la ficha: para eso usa [`tag_conversation`](#tag_conversation).

```chatvoice
tag "Saludo"
tag "Preguntas" "Se hacen algunas preguntas para establecer rapport"
```

### tag_conversation { #tag_conversation }

```sintaxis
tag_conversation <etiqueta> [etiqueta ...]
```

Etiqueta la conversación completa; las etiquetas se guardan en su ficha, donde también se pueden editar. Útil en `cleanup` para clasificar según un análisis.

```chatvoice
if sentimiento == "negativo" then tag_conversation revisar_urgente
tag_conversation revisado auto
```

### info { #info }

```sintaxis
info <tipo> [tipo ...]
```

Muestra datos de depuración en el chat, solo al equipo del proyecto y al personal. Tipos: `slots` (variables), `name` (conversación actual), `strategies`, `status` (resultado del comando anterior).

```chatvoice
info slots
info name status
```

## Análisis al terminar: `cleanup` { #cleanup }

`cleanup` es un guion que se ejecuta **una vez, en segundo plano, cuando la sesión termina**: el usuario cierra el chat, se desconecta o el guion acaba. Nadie lo ve y no retrasa el cierre.

Sirve para analizar la conversación completa con `llm`/`llm_extract` (tienen todo el historial) y guardar el resultado con `save_document` o `tag_conversation`. Ambos aparecen después en la ficha de la conversación.

```yaml
cleanup:
  - llm_extract:
      system: analizar_sentimiento
      user: "Analiza el sentimiento general del usuario en esta conversación"
      output: sentimiento
  - save_document "Sentimiento" "sentimiento" sentimiento
  - if sentimiento == "negativo" then tag_conversation revisar_urgente
  - llm "Resume esta conversación en un párrafo" | save_document "Resumen" "resumen"
```

Puedes usar cualquier comando. Como no hay nadie esperando, `listen` no se detiene: recibe un texto vacío y sigue.

## Página de chat (`config.toml`) { #chat }

Cada proyecto ajusta su página de chat con una sección `[chat]` en su `config.toml`:

```toml
[chat]
room_name = "Estudio de bienestar"   # título del chat (por omisión, el nombre del proyecto)
notice = "Esta conversación se guarda para fines de investigación."
typing_animation = true   # el bot escribe palabra por palabra (se desactiva si se pide menos movimiento)
typing_speed = 30         # más alto = más lento
emoji_picker = true       # botón de emojis junto al campo de texto
presence = true           # punto y texto "Conectado / Desconectado"
export = false            # botón para descargar la conversación
```

El nombre del bot en los mensajes es `settings: _name_system` de `main.yaml`.

Para cambiar el aspecto, crea `templates/api/user/chatbot_interface.html` con `{% extends "user/chatbot_interface_base.html" %}` y redefine solo los bloques que necesites: `chat_header`, `chat_notice`, `chat_empty`, `chat_user_message`, `chat_bot_message`, `chat_input`.

## Errores comunes { #errores }

| Lo que ves | Por qué | Qué hacer |
|---|---|---|
| Al guardar: «comando desconocido» | La línea empieza con algo que no es un comando | Revisa la ortografía contra la [tabla de comandos](#comandos), o antepón `.` si es una función de `plugins/` |
| El chat se corta con «Error interno del bot» | Un comando falló: una función de `exec` lanzó un error, sus argumentos no son expresiones válidas (p. ej. `"{var}"`), `solve` nombra algo que no existe o `return` una variable vacía | Revisa la línea siguiente al último mensaje que viste; con tu cuenta de editor, `info slots` justo antes muestra las variables |
| `llm` no muestra nada | La respuesta se guarda pero no se muestra | Usa <code>llm ... &#124; say</code> |
| `solve mi_sub` dice que no existe | `conversations` no es una lista, o el nombre lleva extensión | `conversations: [mi_sub.yaml]` y `solve mi_sub` |
| Un `while` nunca termina | Nada cambia la variable de la condición | Cámbiala dentro del comando o estrategia; el bucle se corta solo tras 1000 vueltas |
| `say plantilla` muestra «[Error resolving template …]» | La plantilla usa una variable que aún no tiene valor, o el formato no es `MSG` / `TEXT` | Revisa el [formato](#plantillas-formato) y que la variable exista antes |
| Al guardar: error de YAML en una línea con dos puntos | YAML lee «dos puntos y espacio» como clave: valor | Evita «dos puntos y espacio» dentro del texto, o pon la línea completa entre comillas simples: `- 'say "Nota: hola"'` |
| `info` y `tag` no aparecen | Solo los ve el equipo del proyecto y el personal | Prueba con tu cuenta de editor |
